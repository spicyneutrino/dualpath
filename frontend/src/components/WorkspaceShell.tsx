import { createContext, useContext, useEffect, useLayoutEffect, useRef, type ReactNode } from 'react'
import { ChevronDown, Clock3, GitFork, ListChecks, Moon, Sun, Upload, UserRound, UsersRound } from 'lucide-react'
import { Button } from './ui/button'
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuLabel, DropdownMenuRadioGroup,
  DropdownMenuRadioItem, DropdownMenuTrigger,
} from './ui/dropdown-menu'
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover'

export type WorkspaceRoute = 'queue' | 'groups' | 'follow-ups' | 'imports' | 'case'
export type WorkspaceTheme = 'light' | 'dark'
type NavigationRoute = Exclude<WorkspaceRoute, 'case'>

export interface WorkspaceShellProps {
  activeRoute: WorkspaceRoute
  activeCaseId?: string
  cohorts: readonly { id: string; label: string }[]
  cohortId?: string
  onCohortChange: (id: string) => void
  actor?: string
  accountEmail?: string
  sessionMenu?: ReactNode
  contextDetails?: ReactNode
  notices?: readonly string[]
  theme: WorkspaceTheme
  onThemeChange: (theme: WorkspaceTheme) => void
  casePane?: ReactNode
  children?: ReactNode
  navigation?: readonly { route: NavigationRoute; label: string; href: string }[]
}

const defaultNavigation: NonNullable<WorkspaceShellProps['navigation']> = [
  { route: 'queue', label: 'Queue', href: '#/queue' },
  { route: 'groups', label: 'Groups', href: '#/groups' },
  { route: 'follow-ups', label: 'Follow-ups', href: '#/follow-ups' },
  { route: 'imports', label: 'Imports', href: '#/imports' },
]

const navigationIcons = { queue: ListChecks, groups: UsersRound, 'follow-ups': Clock3, imports: Upload }

const WorkspaceNoticesContext = createContext<readonly string[]>([])

export function PageNotices() {
  const notices = useContext(WorkspaceNoticesContext)
  return notices.map(notice => <p className="workspace-notice" key={notice}>{notice}</p>)
}

export function WorkspaceShell({
  activeRoute, activeCaseId, cohorts, cohortId, onCohortChange, actor, accountEmail, sessionMenu, contextDetails, notices = [],
  theme, onThemeChange, casePane, children, navigation = defaultNavigation,
}: WorkspaceShellProps) {
  const navLinks = useRef<HTMLDivElement>(null)
  const main = useRef<HTMLElement>(null)

  useLayoutEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark')
  }, [theme])

  useLayoutEffect(() => {
    const pane = main.current
    if (!pane?.animate || !matchMedia('(prefers-reduced-motion: no-preference)').matches) return
    const fade = pane.animate([{ opacity: 0.78 }, { opacity: 1 }], { duration: 160, easing: 'ease-out' })
    return () => fade.cancel()
  }, [activeRoute, activeCaseId])

  useEffect(() => {
    const scroller = navLinks.current
    const first = scroller?.firstElementChild
    const last = scroller?.lastElementChild
    if (!scroller || !first || !last) return
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        for (const [edge, link] of [['start', first], ['end', last]] as const) {
          if (entry.target === link) scroller.toggleAttribute(`data-more-${edge}`, entry.intersectionRatio < 1)
        }
      }
    }, { root: scroller, threshold: 1, rootMargin: '0px 1px' })
    observer.observe(first)
    observer.observe(last)
    return () => observer.disconnect()
  }, [navigation])

  const cohort = cohorts.find(item => item.id === cohortId)
  const cohortLabel = cohort?.label ?? (cohorts.length ? 'Choose a cohort' : 'No cohorts')
  const home = navigation.find(item => item.route === 'queue')?.href ?? '#/queue'
  const current = activeRoute === 'case' ? 'queue' : activeRoute
  const nextTheme = theme === 'dark' ? 'light' : 'dark'
  const ThemeIcon = theme === 'dark' ? Sun : Moon
  const themeLabel = `Switch to ${nextTheme} theme`
  const words = actor?.trim().split(/\s+/) ?? []
  const initials = words.length > 1
    ? `${[...words[0]][0] ?? ''}${[...words[words.length - 1]][0] ?? ''}`.toLocaleUpperCase()
    : [...(words[0] ?? '')].slice(0, 2).join('').toLocaleUpperCase()
  const avatar = <span className="user-initials" aria-hidden="true">
    {initials || <UserRound />}
  </span>

  return <div className="app-frame">
    <a className="skip-link" href="#main" onClick={event => {
      event.preventDefault()
      const target = main.current?.querySelector<HTMLElement>('h1') ?? main.current
      if (target && !target.hasAttribute('tabindex')) target.tabIndex = -1
      target?.focus()
    }}>Skip to content</a>
    <header className="masthead">
      <a className="brand" href={home} aria-label="DualPath">
        <span className="brand-mark"><GitFork aria-hidden="true" /></span>
        <span className="brand-text">DualPath</span>
      </a>
      <div className="context-bar">
        {cohorts.length ? <DropdownMenu modal={false}>
          <DropdownMenuTrigger asChild>
            <Button type="button" variant="ghost" className="school-switch" aria-label={`Cohort, ${cohortLabel}`}>
              <span>{cohortLabel}</span><ChevronDown aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent className="cohort-menu" collisionPadding={8}>
            <DropdownMenuLabel>School and term</DropdownMenuLabel>
            <DropdownMenuRadioGroup value={cohort?.id ?? ''} onValueChange={onCohortChange}>
              {cohorts.map(item => <DropdownMenuRadioItem key={item.id} value={item.id}>{item.label}</DropdownMenuRadioItem>)}
            </DropdownMenuRadioGroup>
          </DropdownMenuContent>
        </DropdownMenu> : <span className="context-placeholder">{cohortLabel}</span>}
        {contextDetails != null && <div className="context-details">{contextDetails}</div>}
      </div>
      <nav className="primary-nav" aria-label="Main navigation">
        <div className="primary-nav-links" ref={navLinks}>
          {navigation.map(({ route, href, label }) => {
            const Icon = navigationIcons[route]
            return <a href={href} key={route} aria-current={current === route ? 'page' : undefined}>
              <Icon aria-hidden="true" />{label}
            </a>
          })}
        </div>
      </nav>
      <div className="masthead-end">
        <Button type="button" variant="ghost" size="icon" aria-label={themeLabel} title={themeLabel}
          onClick={() => onThemeChange(nextTheme)}>
          <ThemeIcon aria-hidden="true" />
        </Button>
        {sessionMenu != null ? <Popover>
          <PopoverTrigger asChild>
            <Button type="button" variant="ghost" className="user-switch" title={actor}
              aria-label={actor ? `${actor}, account menu` : 'Account menu'}>
              {avatar}
            </Button>
          </PopoverTrigger>
          <PopoverContent aria-label="Account" align="end" className="session-menu" collisionPadding={8}>
            {(actor || accountEmail) && <div className="session-identity">
              <p>Signed in as</p>
              <dl>
                {actor && <div><dt>Counselor</dt><dd>{actor}</dd></div>}
                {accountEmail && <div><dt>Email</dt><dd>{accountEmail}</dd></div>}
              </dl>
            </div>}
            {sessionMenu}
          </PopoverContent>
        </Popover> : actor && <span className="workspace-actor" title={actor}>{avatar}</span>}
      </div>
    </header>
    <main ref={main} id="main" tabIndex={-1} className={casePane != null ? 'case-workspace' : 'work-pane'}>
      {casePane ?? <div className="page-width main-content">
        <WorkspaceNoticesContext.Provider value={notices}>
          {children}
        </WorkspaceNoticesContext.Provider>
      </div>}
    </main>
  </div>
}
