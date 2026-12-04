import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { ArrowLeft, Bell, FileDown, Files, ListChecks, Paperclip, UsersRound } from 'lucide-react'
import { casePath, type Api } from '../../api'
import { caseHref, caseName, gradeLabel, statusLabel, type CaseRow } from '../../model'
import { classify, LANES } from '../../queue'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../../components/ui/dialog'
import { Sheet, SheetContent, SheetDescription, SheetTitle } from '../../components/ui/sheet'
import { uploadPacket } from '../imports/packets'
import { clearFollowUp, formatDue, fromInputValue, saveFollowUp, toInputValue } from '../planning/followUp'
import { approvalAction, CaseIssues, CaseParticipation, CaseRoster, saveReadingCorrection,
  ReviewActionDialog, type ReviewAction, type ShowAction } from './CaseActions'
import { CaseDecision } from './CaseDecision'
import { CaseValues } from './CaseValues'
import { CaseEvidence, type OpenCitation } from './CaseEvidence'
import { AuditHistory, CaseActivity, CaseCourses, CasePanel, CaseRules, CaseStanding,
  CaseStatusMark, courseId, primaryRequirement } from './CaseSections'
import { blockerGroups, caseNameFromDetail, currentPages, errorText, fieldTitle, issueMessage, locateCitation, needsAttention, readingEvidence, reviewFieldCount, reviewReadings,
  weightedGpaNote, type CaseDetail, type Citation, type CourseState, type CoursesResult, type SourcePage, type TermOption } from './case-data'
import './case.css'

type Props = {
  api: Api
  caseId: string
  reviewBlockers?: boolean
  rows: readonly CaseRow[]
  onChange: () => void
  onCohortLoaded: (id: string) => void
  presignedUploads: boolean
  cohort?: { id: string; label: string }
  onError?: (message: string) => void
}

function viewport() {
  return window.matchMedia('(min-width: 1440px)').matches ? 'docked'
    : window.matchMedia('(min-width: 1280px)').matches ? 'replacement'
      : window.matchMedia('(min-width: 1024px)').matches ? 'workspace' : 'mobile'
}

function subscribeViewport(update: () => void) {
  const queries = [1024, 1280, 1440].map(width => window.matchMedia(`(min-width: ${width}px)`))
  queries.forEach(query => query.addEventListener('change', update))
  return () => queries.forEach(query => query.removeEventListener('change', update))
}

function focusVisible(target: HTMLElement | null | undefined) {
  if (!target?.getClientRects().length) return false
  target.focus()
  return true
}

function jumpTo(id: string) {
  const element = document.getElementById(id)
  if (element instanceof HTMLDetailsElement) element.open = true
  const target = element?.hasAttribute('tabindex') ? element
    : element?.querySelector<HTMLElement>('h2, h3, summary, .case-course-open') ?? element
  if (target && !target.matches('button, a[href], summary, [tabindex]')) target.tabIndex = -1
  target?.focus({ preventScroll: true })
  target?.scrollIntoView({ block: 'start' })
}

export function CaseWorkspace(props: Props) {
  const layout = useSyncExternalStore(subscribeViewport, viewport)
  const [listOpen, setListOpen] = useState(false)
  const [sourceCase, setSourceCase] = useState<{ id: string; mode: 'sheet' | 'replacement' } | null>(null)
  const docked = layout === 'docked'
  const replacement = layout === 'replacement'
  const sourceOpen = sourceCase?.id === props.caseId && (sourceCase.mode === 'sheet' || docked || replacement)
  const showList = docked || (replacement ? !sourceOpen : listOpen)
  const root = useRef<HTMLDivElement>(null)
  const studentList = useRef<HTMLElement>(null)
  const lastStudentControl = useRef<HTMLElement | null>(null)
  const nameCounts = new Map<string, number>()
  for (const row of props.rows) {
    const name = caseName(row).toLowerCase()
    nameCounts.set(name, (nameCounts.get(name) ?? 0) + 1)
  }

  useLayoutEffect(() => {
    if (!sourceCase) return
    if (!sourceOpen) setSourceCase(null)
    else if ((docked || replacement) && sourceCase.mode === 'sheet') setSourceCase({ ...sourceCase, mode: 'replacement' })
  }, [docked, replacement, sourceCase, sourceOpen])

  useEffect(() => {
    const trackFocus = (event: FocusEvent) => {
      const target = event.target
      lastStudentControl.current = target instanceof HTMLElement &&
        (studentList.current?.contains(target) || target.id === 'case-students-toggle') ? target : null
    }
    document.addEventListener('focusin', trackFocus)
    return () => document.removeEventListener('focusin', trackFocus)
  }, [])
  useLayoutEffect(() => {
    const previous = lastStudentControl.current
    if (!previous || previous.getClientRects().length ||
      (document.activeElement !== previous && document.activeElement !== document.body)) return
    const toggle = root.current?.querySelector<HTMLElement>('#case-students-toggle')
    const selected = studentList.current?.querySelector<HTMLElement>('[aria-current="page"]')
    if (!focusVisible(toggle) && !focusVisible(selected)) focusVisible(root.current?.querySelector('h1'))
  }, [layout, showList])
  useLayoutEffect(() => {
    const pane = studentList.current
    const current = pane?.querySelector('[aria-current="page"]')
    if (!pane || !current || pane.scrollHeight <= pane.clientHeight) return
    const box = pane.getBoundingClientRect()
    const item = current.getBoundingClientRect()
    if (item.top < box.top + 48 || item.bottom > box.bottom) pane.scrollTop += item.top - box.top - (box.height - item.height) / 2
  }, [props.caseId, props.rows, showList])

  return <div className="case-layout" ref={root} data-list={showList || undefined}
    data-source={(sourceOpen && (docked || replacement)) || undefined}>
    <aside id="case-students" className="case-student-pane" ref={studentList} hidden={!showList} aria-label="Students">
      <h2 tabIndex={-1}>Students <span>{props.rows.length}</span></h2>
      {!props.rows.length && <p className="case-empty">No students in this view.</p>}
      {LANES.map(({ id, label, tone }) => {
        const entries = props.rows.map(row => [row, classify(row)] as const).filter(([, found]) => found.lane === id)
        return entries.length > 0 && <section key={id} aria-labelledby={`case-lane-${id}`}>
          <h3 className="case-student-lane" id={`case-lane-${id}`} data-tone={tone}>
            <CaseStatusMark status={[label, tone]} /><span>{entries.length}</span>
          </h3>
          <ul>{entries.map(([row, { reason }]) => {
            const name = caseName(row)
            const attached = row.has_packet ?? row.status !== 'roster_only'
            const detail = reason && !/ open issues?$/.test(reason) ? reason : undefined
            const identity = (nameCounts.get(name.toLowerCase()) ?? 0) > 1 &&
              (row.student_id ?? row.local_student_id ?? row.roster_id ?? row.case_id)
            const secondary = [identity && `ID ${identity}`, detail].filter(Boolean).join(' · ')
            return <li key={row.case_id}>
              <a className="case-student-item" href={caseHref(row.case_id)} onClick={() => setListOpen(false)}
                aria-label={[name, attached ? 'Packet attached' : 'No packet attached', secondary].filter(Boolean).join(', ')}
                aria-current={row.case_id === props.caseId ? 'page' : undefined}>
                <span className="case-student-main"><strong>{name}</strong>
                  {secondary && <span className="case-student-secondary">{secondary}</span>}
                </span>
              </a>
            </li>
          })}</ul>
        </section>
      })}
    </aside>
    <CaseRecord key={`${props.caseId}:${Boolean(props.reviewBlockers)}`} {...props} layout={layout} listOpen={listOpen}
      onListToggle={() => {
        if (!listOpen) requestAnimationFrame(() => {
          if (!focusVisible(studentList.current?.querySelector('[aria-current="page"]'))) {
            focusVisible(studentList.current?.querySelector('h2'))
          }
        })
        setListOpen(value => !value)
      }}
      sourceOpen={sourceOpen} onSourceOpen={open => setSourceCase(open
        ? { id: props.caseId, mode: docked || replacement ? 'replacement' : 'sheet' } : null)} />
  </div>
}

type RecordProps = Props & {
  layout: ReturnType<typeof viewport>
  listOpen: boolean
  onListToggle: () => void
  sourceOpen: boolean
  onSourceOpen: (open: boolean) => void
}

function CaseRecord({ api, caseId, reviewBlockers, rows, cohort, onChange, onCohortLoaded, presignedUploads, onError, layout, listOpen,
  onListToggle, sourceOpen, onSourceOpen }: RecordProps) {
  const [detail, setDetail] = useState<CaseDetail>()
  const [readError, setReadError] = useState('')
  const [refreshing, setRefreshing] = useState(false)
  const [refresh, reload] = useState(0)
  const [courses, setCourses] = useState<CourseState>({ kind: 'loading' })
  const [term, setTerm] = useState('')
  const [terms, setTerms] = useState<TermOption[]>([])
  const [courseRetry, retryCourses] = useState(0)
  const [showBlockers, setShowBlockers] = useState(Boolean(reviewBlockers) || layout === 'mobile')
  const [valuesEditor, setValuesEditor] = useState<{ compare: boolean; focus?: { path: string; single?: boolean } }>()
  const valuesOpener = useRef<HTMLElement | null>(null)
  const [selectedPage, setSelectedPage] = useState<SourcePage>()
  const [citation, setCitation] = useState<Citation | null>(null)
  const [sourceFocus, requestSourceFocus] = useState(0)
  const handledSourceFocus = useRef(0)
  const [action, setAction] = useState<ReviewAction | null>(null)
  const [saving, setSaving] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const [audit, showAudit] = useState(false)
  const [notice, setNotice] = useState('')
  const [operationError, setOperationError] = useState('')
  const [stickyAction, setStickyAction] = useState(false)
  const heading = useRef<HTMLHeadingElement>(null)
  const record = useRef<HTMLElement>(null)
  const actionBand = useRef<HTMLElement>(null)
  const sourceButton = useRef<HTMLButtonElement>(null)
  const lastSourceControl = useRef<HTMLElement | null>(null)
  const sourceOpener = useRef<HTMLElement | null>(null)
  const dialogOpener = useRef<{ target: HTMLElement; fallback?: string } | null>(null)
  const completedOpener = useRef<typeof dialogOpener.current>(null)
  const mounted = useRef(false)
  const savingRequest = useRef(false)
  const awaitingProcessingResult = useRef(false)
  const onChangeRef = useRef(onChange)
  onChangeRef.current = onChange
  const onCohortLoadedRef = useRef(onCohortLoaded)
  onCohortLoadedRef.current = onCohortLoaded
  const path = casePath(caseId)
  const docked = layout === 'docked'
  const inlineSource = sourceOpen && (docked || layout === 'replacement')
  const sheetOpen = !inlineSource && sourceOpen
  const enrolledRow = rows.find(row => row.case_id === caseId)

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let poll: number | undefined
    async function load() {
      try {
        const next = await api.get<CaseDetail>(path, signal)
        if (signal.aborted) return
        onCohortLoadedRef.current(next.cohort_id ?? '')
        setDetail(next)
        setReadError('')
        setRefreshing(false)
        if (next.status === 'processing') {
          awaitingProcessingResult.current = true
          poll = window.setTimeout(() => void load(), 2500)
        } else if (awaitingProcessingResult.current) {
          awaitingProcessingResult.current = false
          if (next.status === 'failed') {
            setNotice('')
            setOperationError('Packet processing failed.')
          } else {
            setOperationError('')
            setNotice(next.status === 'uploaded' || next.status === 'roster_only' ? '' : 'Packet processing completed.')
          }
          onChangeRef.current()
        }
      } catch (failure) {
        if (!signal.aborted) {
          setReadError(errorText(failure))
          setRefreshing(false)
        }
      }
    }
    void load()
    return () => { controller.abort(); window.clearTimeout(poll) }
  }, [api, path, refresh])

  useEffect(() => {
    if (!detail?.status || detail.status === 'roster_only') return
    if (detail.status === 'processing') {
      setCourses({ kind: 'loading' })
      return
    }
    const controller = new AbortController()
    setCourses(current => current.kind === 'loaded' && current.result.configured &&
      (!term || current.result.term.id === term) ? current : { kind: 'loading' })
    void api.get<CoursesResult>(`${path}/courses${term ? `?term=${encodeURIComponent(term)}` : ''}`, controller.signal)
      .then(result => {
        if (controller.signal.aborted) return
        if (result.configured) setTerms(result.terms)
        else setTerms([])
        setCourses({ kind: 'loaded', result })
      }).catch(failure => {
        if (!controller.signal.aborted) setCourses({ kind: 'error', message: errorText(failure) })
      })
    return () => controller.abort()
  }, [api, path, refresh, term, courseRetry, detail?.status])

  useLayoutEffect(() => {
    const opener = completedOpener.current
    if (!opener || refreshing) return
    completedOpener.current = null
    if (document.activeElement === document.body && !focusVisible(opener.target)) {
      if (!focusVisible(opener.fallback ? document.getElementById(opener.fallback) : null)) focusVisible(heading.current)
    }
  }, [detail, refreshing])

  useEffect(() => {
    const trackFocus = (event: FocusEvent) => {
      const target = event.target
      lastSourceControl.current = target instanceof HTMLElement &&
        (target === sourceButton.current || target.closest('[data-case-source]')) ? target : null
    }
    document.addEventListener('focusin', trackFocus)
    return () => document.removeEventListener('focusin', trackFocus)
  }, [])

  useLayoutEffect(() => {
    const previous = lastSourceControl.current
    const recover = previous && !previous.getClientRects().length &&
      (document.activeElement === previous || document.activeElement === document.body)
    if (inlineSource && (handledSourceFocus.current !== sourceFocus || recover)) focusSource()
    handledSourceFocus.current = sourceFocus
    if (!inlineSource && !sheetOpen && recover) {
      if (!focusVisible(sourceButton.current)) focusVisible(heading.current)
    }
  }, [inlineSource, layout, sheetOpen, sourceFocus])

  useEffect(() => {
    const pane = record.current
    const band = actionBand.current
    if (!pane || !band || layout === 'mobile') return
    const observer = new IntersectionObserver(([entry]) => {
      setStickyAction(entry.rootBounds !== null && entry.boundingClientRect.bottom <= entry.rootBounds.top)
    }, { root: pane, rootMargin: '-56px 0px 0px' })
    observer.observe(band)
    return () => observer.disconnect()
  }, [layout, Boolean(detail)])

  const pages = detail ? currentPages(detail) : []
  const active = citation && locateCitation(pages, citation.evidence)?.document.sha256 === citation.page.document.sha256
    ? citation : null
  const matchedPage = pages.find(item => item.number === selectedPage?.number &&
    item.document.sha256 === selectedPage.document.sha256)
  const readings = detail ? reviewReadings(detail) : []
  const result = courses.kind === 'loaded' && courses.result.configured ? courses.result : null
  const blocking = detail?.open_issues.find(issue => issue.severity === 'blocking')
  const reviewIssue = blocking ?? detail?.open_issues.find(issue => issue.severity === 'warning')
  const placement = result?.courses.find(course => course.status === 'needs_verification')
  const requirement = placement && primaryRequirement(placement)
  const requirementCitation = requirement?.inputs.flatMap(input => {
    const value = detail?.values[input]
    return value ? readingEvidence(value).flatMap(evidence => {
      const page = locateCitation(pages, evidence)
      return page ? [{ evidence, page, label: requirement.title, readingPath: input }] : []
    }) : []
  })[0]
  const issueCitation = reviewIssue?.evidence.flatMap(evidence => {
    const page = locateCitation(pages, evidence)
    const readingPath = reviewIssue.path ?? undefined
    return page ? [{ evidence, page, label: readingPath ? fieldTitle(readingPath) : 'Open issue', readingPath }] : []
  })[0]
  const page = matchedPage ?? issueCitation?.page ?? requirementCitation?.page ?? pages[0]
  const status = detail?.status ?? enrolledRow?.status
  const showEligibility = status !== 'processing'
  const awaitingExtraction = Boolean(detail?.has_packet && !pages.length)
  const canReevaluate = Boolean(detail?.rule_version_stale && pages.length &&
    (status === 'processed' || status === 'in_review'))
  const canProcess = status === 'uploaded' || status === 'failed' ||
    (awaitingExtraction && status !== 'processing' && status !== 'approved')
  const editable = !canProcess && !canReevaluate && (status === 'processed' || status === 'in_review')
  const name = (detail && caseNameFromDetail(detail)) || (enrolledRow && caseName(enrolledRow)) || 'Student case'

  function focusSource() {
    const panel = document.querySelector<HTMLElement>('[data-case-source]')
    if (!focusVisible(panel?.querySelector('.case-page-picker'))) focusVisible(panel?.querySelector('h2'))
  }

  function returnFromSource() {
    const back = sourceOpener.current
    sourceOpener.current = null
    if (!focusVisible(back) && !focusVisible(sourceButton.current)) focusVisible(heading.current)
  }

  function closeSource() {
    onSourceOpen(false)
    requestAnimationFrame(returnFromSource)
  }

  useEffect(() => {
    if (!inlineSource) return
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || document.querySelector('dialog[open], [role="dialog"][data-state="open"]')) return
      if (layout === 'replacement' || lastSourceControl.current) closeSource()
    }
    window.addEventListener('keydown', escape)
    return () => window.removeEventListener('keydown', escape)
  })

  const openCitation: OpenCitation = (target, selected) => {
    sourceOpener.current = target
    setCitation(selected)
    setSelectedPage(selected.page)
    onSourceOpen(true)
    requestSourceFocus(value => value + 1)
  }

  function openValues(target: HTMLElement, focusPath?: string) {
    valuesOpener.current = target
    const single = Boolean(focusPath && layout !== 'mobile')
    const reading = single ? readings.find(value => value.path === focusPath) : undefined
    const source = reading && readingEvidence(reading).find(item => item.page != null && locateCitation(pages, item))
    const citedPage = locateCitation(pages, source)
    const documentType = focusPath?.startsWith('fields.application.') || focusPath?.startsWith('fields.certification.')
      ? 'application_' : focusPath?.startsWith('fields.transcript.') ? 'transcript' : undefined
    const comparisonPage = citedPage ?? (single && documentType
      ? pages.find(item => item.document.label.startsWith(documentType)) : undefined)
    if (single) {
      setCitation(source && citedPage && focusPath
        ? { evidence: source, page: citedPage, label: fieldTitle(focusPath), readingPath: focusPath } : null)
      setSelectedPage(comparisonPage)
    }
    setValuesEditor({ compare: Boolean(comparisonPage),
      focus: focusPath ? { path: focusPath, single } : undefined })
  }

  function selectComparisonCitation(_target: HTMLElement, selected: Citation) {
    setCitation(selected)
    setSelectedPage(selected.page)
    setValuesEditor(editor => editor && { ...editor, compare: true })
  }

  function toggleComparison() {
    if (!valuesEditor) return
    if (!valuesEditor.compare && !matchedPage) {
      const focused = readings.find(reading => reading.path === valuesEditor.focus?.path)
      const source = focused && readingEvidence(focused).map(item => locateCitation(pages, item)).find(Boolean)
      const original = source ?? pages.find(item => item.document.label === 'transcript')
      if (original) {
        setSelectedPage(original)
        setCitation(null)
      }
    }
    setValuesEditor({ ...valuesEditor, compare: !valuesEditor.compare })
  }

  const showAction: ShowAction = (target, next, fallback) => {
    if (refreshing || readError) return
    dialogOpener.current = { target, fallback }
    setAction(next)
  }

  function returnFromDialog() {
    const opener = dialogOpener.current
    dialogOpener.current = null
    if (!focusVisible(opener?.target) && !focusVisible(opener?.fallback ? document.getElementById(opener.fallback) : null)) {
      focusVisible(heading.current)
    }
  }

  const write = (suffix: string, data: object) => api.post(path + suffix, data)

  async function perform(operation: () => Promise<string>) {
    if (savingRequest.current) return
    savingRequest.current = true
    setSaving(true)
    setOperationError('')
    setNotice('')
    try {
      const message = await operation()
      if (mounted.current) {
        const destination = action?.returnTo ? document.getElementById(action.returnTo) : null
        if (destination) dialogOpener.current = { target: destination }
        completedOpener.current = dialogOpener.current
        setRefreshing(true)
        reload(value => value + 1)
        setNotice(message)
        setAction(null)
      }
      onChangeRef.current()
    } catch (failure) {
      if (mounted.current) onError?.(errorText(failure))
      throw failure
    } finally {
      savingRequest.current = false
      if (mounted.current) setSaving(false)
    }
  }

  async function download(kind: 'summary' | 'packet') {
    setDownloading(true)
    setOperationError('')
    try {
      const blob = await api.blob(`${path}/${kind}.pdf`)
      if (!mounted.current) return
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `${caseId}-${kind}.pdf`
      document.body.append(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (failure) {
      if (mounted.current) {
        setOperationError(errorText(failure))
        onError?.(errorText(failure))
      }
    } finally {
      if (mounted.current) setDownloading(false)
    }
  }

  const packetAction: ReviewAction = {
    title: detail?.has_packet ? 'Replace packet' : 'Attach packet',
    description: detail?.has_packet ? 'A different packet starts a new review. The old corrections stay in the audit history.'
      : 'Attach a PDF or image to this student’s case.',
    submit: detail?.has_packet ? 'Replace packet' : 'Attach packet',
    fields: [{ name: 'file', label: 'Packet file', file: true }],
    focusCancel: detail?.has_packet,
    perform: async data => {
      await uploadPacket(api, data.get('file') as File, presignedUploads, {}, caseId)
      return 'Packet attached.'
    },
  }

  const processLabel = status === 'failed' || detail?.processing_retry_available ? 'Retry processing' : 'Process packet'
  const processAction: ReviewAction = {
    title: processLabel,
    description: 'Extract and reconcile values from the attached packet.',
    submit: processLabel,
    fields: [], focusCancel: true,
    perform: async () => {
      const result = await api.post<Pick<CaseDetail, 'status'>>(`${path}/process`)
      if (result.status === 'processing') {
        awaitingProcessingResult.current = true
        return 'Packet queued for processing.'
      }
      return 'Packet processing completed.'
    },
  }
  const reevaluateAction: ReviewAction = {
    title: 'Evaluate current rules',
    description: 'Apply the updated rules to the values on this case.',
    submit: 'Evaluate rules', fields: [], focusCancel: true,
    perform: async () => {
      await api.post(`${path}/rules/reevaluate`)
      return 'The case was evaluated under the current rules.'
    },
  }
  const next = !detail ? null : canReevaluate
    ? { label: reevaluateAction.title, reason: 'The packet rules have changed since the last review.', action: reevaluateAction }
    : status === 'roster_only'
    ? { label: 'Attach packet', reason: 'This student has no packet attached.', action: packetAction }
    : canProcess
      ? { label: processAction.title, reason: status === 'failed'
        ? (reviewIssue && issueMessage(reviewIssue)) || 'Packet processing failed.'
        : 'The attached packet is ready to process.', action: processAction }
      : status === 'processing'
        ? detail.processing_retry_available
          ? { label: processLabel, reason: 'The last processing attempt has timed out. Retry the same packet.', action: processAction }
          : { label: 'Check processing status', reason: 'The packet is processing. Results will appear here.', checkStatus: true }
        : status === 'approved'
          ? { label: detail.has_packet ? 'Download packet' : 'Download summary', reason: 'The case is approved.', download: true }
          : reviewIssue
            ? { label: blocking ? 'Review blockers' : 'Review open issues', reason: issueMessage(reviewIssue),
              destination: blocking ? 'case-review-blockers' : 'case-issues', citation: issueCitation }
            : courses.kind === 'loading'
              ? { label: null, reason: 'Course checks are loading. Packet review has no open issues.' }
              : courses.kind === 'error'
                ? { label: 'Retry course checks', reason: 'Course checks could not load. Packet review has no open issues.',
                  retryCourses: true }
                : placement && requirement
                  ? { label: `Verify ${placement.code} placement`, reason: requirement.reason,
                    destination: courseId(placement.code), citation: requirementCitation }
                  : { label: 'Approve case', reason: 'Packet review has no open issues.', action: approvalAction(detail, write) }

  const runNext = (target: HTMLElement) => {
    if (next?.action) showAction(target, next.action, 'case-heading')
    else if (next?.download) void download(detail?.has_packet ? 'packet' : 'summary')
    else if (next?.retryCourses) retryCourses(value => value + 1)
    else if (next?.checkStatus && !refreshing) {
      setRefreshing(true)
      reload(value => value + 1)
    } else if (next?.destination) {
      if (next.destination === 'case-review-blockers') setShowBlockers(true)
      if (next.citation) {
        setSelectedPage(next.citation.page)
        setCitation(next.citation)
      }
      jumpTo(next.destination)
    }
  }

  function schedule(kind: 'snooze' | 'reminder'): ReviewAction {
    const label = kind === 'snooze' ? 'Snooze' : 'Set reminder'
    return {
      title: label, submit: label, description: kind === 'snooze'
        ? 'Move this student to Snoozed until the date you choose. They return to your active work then.'
        : 'Add this student to Follow-ups on the date you choose. Their place in the queue does not change.',
      fields: [{ name: 'due', label: 'Date and time', dateTime: true,
        initial: detail?.follow_up?.kind === kind ? toInputValue(detail.follow_up.due_at) : undefined },
      { name: 'note', label: 'Note', optional: true, multiline: true, initial: detail?.follow_up?.note ?? undefined }],
      perform: async data => {
        const due = fromInputValue(String(data.get('due') ?? ''))
        if (!due || Date.parse(due) <= Date.now()) throw new Error('Choose a date and time in the future.')
        await saveFollowUp(api, caseId, { kind, due_at: due, note: String(data.get('note') ?? '').trim() })
        return kind === 'snooze' ? 'Case snoozed.' : 'Reminder saved.'
      },
    }
  }

  const citationProps = { pages, active, onOpen: openCitation }
  const nextCitation = next?.citation
  const valuesAttention = readings.filter(needsAttention).length
  const sourceValuesButton = <button type="button" className="case-text-button"
    onClick={event => openValues(event.currentTarget)}><ListChecks aria-hidden="true" />View extracted info</button>
  const evidence = <CaseEvidence api={api} caseId={caseId} pages={pages} page={page} citation={active}
    canRelabel={editable}
    onPage={selected => { setSelectedPage(selected); setCitation(null) }}
    onRefresh={() => reload(value => value + 1)} />

  const rosterOnly = status === 'roster_only'
  const blockingCount = detail?.open_issues.filter(issue => issue.severity === 'blocking').length ?? 0
  const blocked = editable && blockingCount > 0
  const groups = detail ? blockerGroups(detail.open_issues) : []
  const readingPaths = new Set(readings.map(reading => reading.path))
  const nextIsApproval = editable && next?.label === 'Approve case'
  const facts = rosterOnly && enrolledRow ? [
    enrolledRow.grade_level && gradeLabel(enrolledRow.grade_level),
    enrolledRow.unweighted_gpa && `Unweighted GPA ${enrolledRow.unweighted_gpa}`,
    enrolledRow.weighted_gpa && `Weighted GPA ${enrolledRow.weighted_gpa}`,
    enrolledRow.act_composite && `ACT ${enrolledRow.act_composite}`,
  ].filter((fact): fact is string => Boolean(fact)) : []
  const decisionHeading = !detail ? '' : status === 'approved' ? 'Approved' : rosterOnly ? 'No packet yet'
    : status === 'processing' ? 'Processing packet' : status === 'failed' ? 'Processing failed'
      : canProcess ? 'Ready to process' : blocked ? 'Not ready to approve' : editable ? 'Ready for your decision' : 'Packet in review'
  const decisionReason = blocked
    ? 'Resolve the packet issues before approving.'
    : next?.reason ?? ''
  const nextButton = next?.label && !nextIsApproval && status !== 'approved' || (status === 'approved' && next?.download)
    ? <button type="button" className={blocked || status === 'approved' ? 'case-button' : 'case-button case-primary'}
      disabled={Boolean(readError)} onClick={event => runNext(event.currentTarget)}>
      {next.action === packetAction && <Paperclip aria-hidden="true" />}{next.label}</button> : null
  const nextCitationButton = nextCitation && !blocked && <button type="button" className="case-page-ref"
    aria-label={`Page ${nextCitation.page.number} for the next action`}
    onClick={event => openCitation(event.currentTarget, nextCitation)}>p. {nextCitation.page.number}</button>
  const followUpLine = detail?.follow_up && <p className="case-meta-text case-follow-up">
    {detail.follow_up.kind === 'snooze' ? 'Snoozed until' : 'Reminder on'}{' '}
    <time dateTime={detail.follow_up.due_at}>{formatDue(detail.follow_up.due_at)}</time>
    {detail.follow_up.note && <> · {detail.follow_up.note}</>}{' '}
    <button type="button" className="case-text-button"
      onClick={event => detail.follow_up && showAction(event.currentTarget, {
        title: 'Clear follow-up', description: 'Remove the scheduled follow-up.', submit: 'Clear follow-up', fields: [], focusCancel: true,
        perform: async () => { if (detail.follow_up) await clearFollowUp(api, caseId, detail.follow_up); return 'Follow-up cleared.' },
      }, 'case-decision-title')}>Clear follow-up</button>
  </p>

  return <>
    <section className="record-pane case-record-pane" aria-labelledby="case-heading" ref={record}>
      <header className="case-header case-record-header">
        <a className="case-back" href="#/queue" aria-label="Back to queue"><ArrowLeft aria-hidden="true" /><span>Back to queue</span></a>
        <h1 id="case-heading" tabIndex={-1} ref={heading} title={name}>{name}</h1>
        <div className="case-header-actions">
          {(layout === 'workspace' || layout === 'mobile') && <button id="case-students-toggle" type="button" className="case-button"
            aria-expanded={listOpen} aria-controls="case-students" onClick={onListToggle}><UsersRound aria-hidden="true" />Students</button>}
          {layout !== 'mobile' && next?.label && <button type="button" className="case-button case-primary case-sticky-action"
            data-shown={stickyAction || undefined} onClick={event => runNext(event.currentTarget)}>{next.label}</button>}
          {detail && <>
            {next?.action !== packetAction && status !== 'processing' && status !== 'approved' &&
              <button type="button" className="case-text-button" onClick={event => showAction(event.currentTarget, packetAction)}>
                <Paperclip aria-hidden="true" />{packetAction.title}</button>}
            <button type="button" className="case-text-button" disabled={downloading} onClick={() => void download('summary')}>
              <FileDown aria-hidden="true" />Summary PDF</button>
            <button type="button" className="case-text-button" onClick={event => showAction(event.currentTarget, schedule('reminder'))}>
              <Bell aria-hidden="true" />Set reminder</button>
          </>}
          {(pages.length > 0 || sourceOpen) && <button type="button" className="case-button"
            ref={sourceButton} aria-expanded={sourceOpen}
            onClick={event => {
              if (sourceOpen) closeSource()
              else {
                sourceOpener.current = event.currentTarget
                onSourceOpen(true)
                requestSourceFocus(value => value + 1)
              }
            }}><Files aria-hidden="true" />{sourceOpen ? 'Close documents' : 'View documents'}</button>}
        </div>
      </header>
      <div className="case-record-content">
        {readError && <div className="case-panel case-panel-body">
          <p role="alert">Could not load the case. {readError}</p>
          <button type="button" className="case-button" onClick={() => reload(value => value + 1)}>Retry case</button>
        </div>}
        {!detail && !readError && <p role="status">Loading case…</p>}
        {detail && <>
          <CaseDecision detail={detail} heading={decisionHeading} count={blocked ? `${blockingCount} blocking` : undefined}
            reason={decisionReason} facts={facts} note={rosterOnly ? undefined : weightedGpaNote(detail)}
            groups={groups} readingPaths={readingPaths} issueTotal={detail.open_issues.length} blocked={blocked} editable={editable}
            feedback={refreshing ? `${notice} Refreshing the case…` : notice} error={operationError}
            next={next?.destination !== 'case-issues' && next?.destination !== 'case-review-blockers' && <>{nextButton}{nextCitationButton}</>}
            followUp={followUpLine} bandRef={actionBand} showBlockers={showBlockers}
            onToggleBlockers={() => setShowBlockers(open => !open)}
            pages={pages} active={active} onOpen={openCitation} onValues={openValues}
            onApprove={target => showAction(target, approvalAction(detail, write), 'case-decision-title')}
            onOverride={target => showAction(target, approvalAction(detail, write, true), 'case-decision-title')}
            onReopen={target => showAction(target, approvalAction(detail, write), 'case-decision-title')}
            onSnooze={target => showAction(target, schedule('snooze'))}
            onJump={jumpTo}
            onIssues={() => jumpTo('case-issues')} />
          <div className="case-record-meta">
            {enrolledRow?.grade_level && <span>{gradeLabel(enrolledRow.grade_level)}</span>}
            {result && !rosterOnly && showEligibility && <span>{result.term.label}</span>}
            {!rosterOnly && status !== 'approved' && <span>{statusLabel[detail.status]}</span>}
          </div>
          {!rosterOnly && showEligibility && <CaseStanding courses={courses} />}
          {!rosterOnly && readings.length > 0 && <CasePanel id="case-values" title="Extracted values"
            meta={reviewFieldCount(readings.length, valuesAttention)}
            action={<button type="button" className="case-button" onClick={event => openValues(event.currentTarget)}>
              <ListChecks aria-hidden="true" />View extracted info
            </button>}>{null}</CasePanel>}
          {!rosterOnly && showEligibility && <CaseCourses {...citationProps} courses={courses} term={term} terms={terms} onTermChange={setTerm}
            onRetry={() => retryCourses(value => value + 1)} values={detail.values} />}
          {detail.open_issues.length > 0 && <CaseIssues {...citationProps} issues={detail.open_issues} values={readings}
            editable={editable} onReading={openValues} write={write} onAction={showAction} />}
          {!rosterOnly && showEligibility && detail.rules.length > 0 && <CaseRules {...citationProps} detail={detail} />}
          <div className="case-secondary">
            <div className="case-paired-panels">
              <CaseRoster detail={detail} cohortLabel={cohort && cohort.id === detail.cohort_id ? cohort.label : undefined}
                editable={editable} write={write} onAction={showAction} />
              <CaseParticipation {...citationProps} detail={detail} write={write} onAction={showAction}
                courseOptions={result?.courses.map(course => ({ value: course.code, label: `${course.code} ${course.title}` })) ?? []}
                terms={terms} />
            </div>
            <CaseActivity audit={detail.audit} onAudit={target => {
              dialogOpener.current = { target, fallback: 'case-activity-title' }
              showAudit(true)
            }} />
          </div>
          {(detail.extraction_mode !== 'real' || detail.dev_auth_insecure) && <p className="case-meta-text case-environment">
            {[detail.extraction_mode === 'fixture' && 'Fixture extraction', detail.extraction_mode === 'unknown' && 'Extraction mode unknown',
              detail.dev_auth_insecure && 'Insecure local dev auth'].filter(Boolean).join(' · ')}
          </p>}
          {detail.has_packet && status !== 'approved' && <button type="button" className="case-text-button case-download-packet"
            disabled={downloading} onClick={() => void download('packet')}>Packet PDF</button>}
        </>}
      </div>
    </section>
    {inlineSource && <aside className="case-source-pane" data-case-source aria-labelledby="case-source-title">
      <div className="case-source-card">
        <header className="case-source-header"><h2 id="case-source-title" tabIndex={-1}>Documents</h2>
          <button type="button" className="case-button" onClick={closeSource}>Close</button>
        </header>
        <div className="case-source-tools">{sourceValuesButton}</div>
        {evidence}
      </div>
    </aside>}
    {sheetOpen && <Sheet open onOpenChange={open => { if (!open) onSourceOpen(false) }}>
      <SheetContent className="case-source-sheet" data-case-source showCloseButton={false}
        onOpenAutoFocus={event => { event.preventDefault(); focusSource() }}
        onCloseAutoFocus={event => {
          event.preventDefault()
          if (!sourceOpener.current) return
          if (viewport() === 'docked' || (viewport() === 'replacement' && sourceOpen)) focusSource()
          else returnFromSource()
        }}>
        <header className="case-source-header">
          <SheetTitle tabIndex={-1}>Documents</SheetTitle>
          <SheetDescription className="sr-only">Review the current packet pages and their extracted values.</SheetDescription>
          <button type="button" className="case-button" onClick={() => onSourceOpen(false)}>Close</button>
        </header>
        <div className="case-source-tools">{sourceValuesButton}</div>
        {evidence}
      </SheetContent>
    </Sheet>}
    {valuesEditor && <CaseValues readings={readings} pages={pages} active={active}
      editable={editable} refreshing={refreshing} readError={readError} focus={valuesEditor.focus}
      onRetryRefresh={() => { setRefreshing(true); reload(value => value + 1) }}
      comparison={valuesEditor.compare ? evidence : undefined} onCompare={toggleComparison}
      onOpen={selectComparisonCitation}
      onSave={async (reading, value, reason) => {
        const { values, audit, status } = await saveReadingCorrection(reading, value, reason, pages, active,
          (suffix, data) => api.post<Pick<CaseDetail, 'values' | 'audit' | 'status'>>(path + suffix, data))
        if (mounted.current) setDetail(current => current && { ...current, values, audit, status })
      }}
      onSaved={count => {
        setNotice(`${count} ${count === 1 ? 'correction' : 'corrections'} saved.`)
        setRefreshing(true)
        reload(value => value + 1)
        onChangeRef.current()
      }}
      onDismiss={() => setValuesEditor(undefined)}
      onReturnFocus={() => {
        if (!focusVisible(valuesOpener.current) && !focusVisible(document.getElementById('case-review-blockers')) &&
          !focusVisible(sourceButton.current)) focusVisible(heading.current)
        valuesOpener.current = null
      }} />}
    {action && <ReviewActionDialog action={action} saving={saving} onDismiss={() => setAction(null)}
      onSubmit={perform} onReturnFocus={returnFromDialog} />}
    {audit && detail && <Dialog open onOpenChange={showAudit}>
      <DialogContent className="case-modal" onCloseAutoFocus={event => { event.preventDefault(); returnFromDialog() }}>
        <DialogTitle className="case-modal-title">Audit trail</DialogTitle>
        <DialogDescription>Recorded changes and processing events for this case.</DialogDescription>
        <AuditHistory audit={detail.audit} pages={pages} />
      </DialogContent>
    </Dialog>}
  </>
}
