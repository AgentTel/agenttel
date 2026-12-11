import { lazy, Suspense } from 'react'
import { Routes, Route, Navigate, useLocation } from 'react-router-dom'
import { ErrorBoundary } from './components/ErrorBoundary'
import { TooltipProvider } from './components/Tooltip'
import { CommandPalette } from './components/CommandPalette'
import { ChatPanelWrapper } from './components/ChatPanelWrapper'
import { AuthProvider } from './auth/AuthContext'
import { useAuth } from './auth/useAuth'
import { SidebarProvider, Sidebar, TopBar, UnderDrawer, useSidebar, PageTitleProvider } from './components/layout'
import { DockProvider, useDockedWidth } from './components/layout/DockContext'
import { PageScroll } from './components/layout/PageScroll'
import { MAIN_CONTENT_ID, SkipLink } from './components/layout/SkipLink'
import { ThemeProvider } from './contexts/ThemeContext'
import { TimeRangeProvider } from './contexts/TimeRangeContext'
import { PreferencesProvider } from './contexts/PreferencesContext'
import { ChatPanelProvider } from './contexts/ChatPanelContext'
import { CommandPaletteProvider } from './contexts/CommandPaletteContext'
import { LLMStatusProvider } from './contexts/LLMStatusContext'
import { FeedProvider } from './contexts/FeedContext'
import { useDrillLink } from './hooks/useDrillLink'
import { extensions } from '@extensions'
import { Banner } from '@/ui/Banner'
import { Toasts } from '@/ui/Toasts'
import { DEFAULT_QUICKSTART_URL, WriteAccessProvider } from '@/ui/WriteAccess'
import { CORE_ROUTES, DRILL_PAGES } from './routes'

const NotFound = lazy(() => import('./pages/NotFound').then(m => ({ default: m.NotFound })))
const Login = lazy(() => import('./pages/Login').then(m => ({ default: m.Login })))
const Signup = lazy(() => import('./pages/Signup').then(m => ({ default: m.Signup })))
// The component gallery is for development only: production builds drop it.
const UiGallery = import.meta.env.DEV ? lazy(() => import('./ui/gallery/Gallery').then(m => ({ default: m.Gallery }))) : null

function PageLoader() {
  return (
    <div className="flex items-center justify-center py-32">
      <div className="flex flex-col items-center gap-3">
        <div className="w-8 h-8 border-2 border-primary-600 border-t-transparent rounded-full animate-spin" />
        <span className="text-sm text-surface-600">Loading...</span>
      </div>
    </div>
  )
}

export function App() {
  return (
    <ThemeProvider>
      <PreferencesProvider>
        <TimeRangeProvider>
          <ChatPanelProvider rightEdgePages={DRILL_PAGES}>
            <DrillLink />
            <TooltipProvider>
              <PageScroll />
              <Toasts />
              <Routes>
                {UiGallery && (
                  <Route path="/dev/ui" element={<Suspense fallback={<PageLoader />}><UiGallery /></Suspense>} />
                )}
                <Route path="*" element={
                  <AuthProvider>
                    <Suspense fallback={<PageLoader />}>
                      <AppRoutes />
                    </Suspense>
                  </AuthProvider>
                } />
              </Routes>
            </TooltipProvider>
          </ChatPanelProvider>
        </TimeRangeProvider>
      </PreferencesProvider>
    </ThemeProvider>
  )
}

/**
 * A drill-down the URL names holds the window's right edge from the first paint, so it's held here, above the pages:
 * until its page has the panel (the page's code or its SLO still on their way), the chat's ways and Escape close it as
 * its X would (useDrillLink).
 */
function DrillLink() {
  useDrillLink(DRILL_PAGES)
  return null
}

function AppRoutes() {
  const { isAuthenticated, authEnabled, user, readOnlyDemo } = useAuth()

  if (authEnabled === null) {
    return <PageLoader />
  }

  // No sign-in at all, or a visitor to the public read-only demo, who reads
  // everything as a viewer: the app itself, without the account controls
  if (!authEnabled || (readOnlyDemo && !isAuthenticated)) {
    return <AuthenticatedLayout showLogout={false} />
  }

  return (
    <Routes>
      <Route path="/login" element={
        isAuthenticated ? <Navigate to="/" replace /> : <Login />
      } />
      <Route path="/signup" element={
        isAuthenticated ? <Navigate to="/" replace /> : <Signup />
      } />
      {/* The setup wizard retired: Home's checklist and Connect your app do its job */}
      <Route path="/onboarding" element={<Navigate to="/" replace />} />
      <Route path="/*" element={
        isAuthenticated
          ? <AuthenticatedLayout showLogout username={user?.username} />
          : <UnauthenticatedCatchAll />
      } />
    </Routes>
  )
}

function AuthenticatedLayout({ showLogout = true, username }: { showLogout?: boolean; username?: string }) {
  const { readOnlyDemo, quickstartUrl, user } = useAuth()
  return (
    <WriteAccessProvider readOnlyDemo={readOnlyDemo} role={user?.role ?? null} quickstartUrl={quickstartUrl}>
    <LLMStatusProvider>
    <CommandPaletteProvider>
      <SidebarProvider>
        <PageTitleProvider>
          <FeedProvider>
            <div className="min-h-screen bg-[var(--color-bg-primary)]">
              {/* The first Tab stop: Skip to content. Under the phone drawer with the page it goes to */}
              <UnderDrawer data-print="hide"><SkipLink /></UnderDrawer>
              <CommandPalette />
              <TopBar />
              <Sidebar showLogout={showLogout} username={username} />

              <ContentArea>
              {/* Focus comes here from Skip to content only while the page has no heading: no ring on the whole page */}
              <main id={MAIN_CONTENT_ID} className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6 focus:outline-none">
                {readOnlyDemo && <DemoBanner quickstartUrl={quickstartUrl ?? DEFAULT_QUICKSTART_URL} />}
                <ErrorBoundary>
                  <Suspense fallback={<PageLoader />}>
                    <Routes>
                      {CORE_ROUTES.map(route => (
                        <Route key={route.path} path={route.path} element={route.element} />
                      ))}
                      {extensions.routes.map(route => (
                        <Route key={route.path} path={route.path} element={route.element} />
                      ))}
                      <Route path="*" element={<NotFound />} />
                    </Routes>
                  </Suspense>
                </ErrorBoundary>
              </main>
            </ContentArea>
              {/* The chat panel comes after the page, for Tab and for a screen reader: restored open, not asked for,
                  it's never the first stop. Like the page, it's under the phone drawer's overlay: inert while it's
                  open, and drawn under the drawer (ChatPanel) */}
              <UnderDrawer data-print="hide"><ChatPanelWrapper /></UnderDrawer>
            </div>
          </FeedProvider>
        </PageTitleProvider>
      </SidebarProvider>
    </CommandPaletteProvider>
    </LLMStatusProvider>
    </WriteAccessProvider>
  )
}

/** The live demo says what it is on every page, with the way to run it yourself. */
function DemoBanner({ quickstartUrl }: { quickstartUrl: string }) {
  return (
    <Banner tone="info" title="Live demo." className="mb-4">
      Read-only, with sample traffic and no LLM key; the data resets every night.{' '}
      <a href={quickstartUrl} target="_blank" rel="noreferrer" className="font-medium text-accent-text hover:underline">
        Run it yourself in a few minutes →
      </a>
    </Banner>
  )
}

function UnauthenticatedCatchAll() {
  const location = useLocation()
  const Landing = extensions.landing
  if (location.pathname === '/' && Landing) {
    return <Landing />
  }
  return <Navigate to="/login" replace />
}

function ContentArea({ children }: { children: React.ReactNode }) {
  const { collapsed } = useSidebar()
  const inset = collapsed ? 56 : 240
  return (
    <DockProvider inset={inset}>
      <DockedContent inset={inset}>{children}</DockedContent>
    </DockProvider>
  )
}

/** The page, between the sidebar and a panel docked on the right (a chart's drill-down). */
function DockedContent({ inset, children }: { inset: number; children: React.ReactNode }) {
  const docked = useDockedWidth()
  return (
    <UnderDrawer
      className="sidebar-content transition-[margin-left] duration-200 mt-10"
      style={docked ? { marginLeft: inset, marginRight: docked } : { marginLeft: inset }}
    >
      {children}
    </UnderDrawer>
  )
}
