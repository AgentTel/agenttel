import { lazy, Suspense } from 'react'
import { Routes, Route, Navigate, useLocation } from 'react-router-dom'
import { Toaster } from 'sonner'
import { ErrorBoundary } from './components/ErrorBoundary'
import { TooltipProvider } from './components/Tooltip'
import { CommandPalette } from './components/CommandPalette'
import { ChatPanelWrapper } from './components/ChatPanelWrapper'
import { AuthProvider } from './auth/AuthContext'
import { useAuth } from './auth/useAuth'
import { SidebarProvider, Sidebar, TopBar, useSidebar, PageTitleProvider } from './components/layout'
import { ThemeProvider } from './contexts/ThemeContext'
import { TimeRangeProvider } from './contexts/TimeRangeContext'
import { PreferencesProvider } from './contexts/PreferencesContext'
import { ChatPanelProvider } from './contexts/ChatPanelContext'
import { LLMStatusProvider } from './contexts/LLMStatusContext'
import { FeedProvider } from './contexts/FeedContext'
import { extensions } from '@extensions'
import { Banner } from '@/ui/Banner'
import { DEFAULT_QUICKSTART_URL, WriteAccessProvider } from '@/ui/WriteAccess'

const AgentHome = lazy(() => import('./pages/AgentHome').then(m => ({ default: m.AgentHome })))
const Decisions = lazy(() => import('./pages/Decisions').then(m => ({ default: m.Decisions })))
const Slos = lazy(() => import('./pages/Slos').then(m => ({ default: m.Slos })))
const SettingsPage = lazy(() => import('./pages/Settings').then(m => ({ default: m.Settings })))
const AgentDetail = lazy(() => import('./pages/AgentDetailRouter').then(m => ({ default: m.AgentDetailRouter })))
const NotFound = lazy(() => import('./pages/NotFound').then(m => ({ default: m.NotFound })))
const Login = lazy(() => import('./pages/Login').then(m => ({ default: m.Login })))
const Signup = lazy(() => import('./pages/Signup').then(m => ({ default: m.Signup })))
const Traces = lazy(() => import('./pages/Traces').then(m => ({ default: m.Traces })))
const TraceDetail = lazy(() => import('./pages/TraceDetail').then(m => ({ default: m.TraceDetail })))
const ServicesViews = lazy(() => import('./pages/ServicesViews').then(m => ({ default: m.ServicesViews })))
const ServiceDetail = lazy(() => import('./pages/ServiceDetail').then(m => ({ default: m.ServiceDetail })))
const SloDetail = lazy(() => import('./pages/SloDetail').then(m => ({ default: m.SloDetail })))
const ReliabilityReport = lazy(() => import('./pages/ReliabilityReport').then(m => ({ default: m.ReliabilityReport })))
const Notifications = lazy(() => import('./pages/Notifications').then(m => ({ default: m.Notifications })))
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
          <ChatPanelProvider>
            <TooltipProvider>
              <Toaster position="bottom-right" richColors closeButton />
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

function AppRoutes() {
  const { isAuthenticated, authEnabled, user, readOnlyDemo } = useAuth()

  if (authEnabled === null) {
    return <PageLoader />
  }

  // No sign-in at all, or a visitor to the public read-only demo (#242), who reads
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
      {/* The setup wizard retired (Q3): Home's checklist and Connect your app do its job */}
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
      <SidebarProvider>
        <PageTitleProvider>
          <FeedProvider>
            <div className="min-h-screen bg-[var(--color-bg-primary)]">
              <CommandPalette />
              <div data-print="hide"><ChatPanelWrapper /></div>
              <TopBar />
              <Sidebar showLogout={showLogout} username={username} />

              <ContentArea>
              <main className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6">
                {readOnlyDemo && <DemoBanner quickstartUrl={quickstartUrl ?? DEFAULT_QUICKSTART_URL} />}
                <ErrorBoundary>
                  <Suspense fallback={<PageLoader />}>
                    <Routes>
                      <Route path="/" element={<AgentHome />} />
                      <Route path="/dashboard" element={<Navigate to="/" replace />} />
                      <Route path="/feed" element={<Navigate to="/" replace />} />
                      <Route path="/report" element={<ReliabilityReport />} />
                      <Route path="/services" element={<ServicesViews />} />
                      <Route path="/services/:serviceName" element={<ServiceDetail />} />
                      <Route path="/slos" element={<Slos />} />
                      <Route path="/slos/:sloId" element={<SloDetail />} />
                      <Route path="/decisions" element={<Decisions />} />
                      <Route path="/settings" element={<Navigate to="/settings/general" replace />} />
                      <Route path="/settings/:section" element={<SettingsPage />} />
                      <Route path="/agents/:agentId" element={<AgentDetail />} />
                      <Route path="/traces" element={<Traces />} />
                      <Route path="/traces/:traceId" element={<TraceDetail />} />
                      <Route path="/notifications" element={<Notifications />} />
                      {/* Old places, kept for bookmarks: Approvals is Decisions (DS4), Topology is the
                          Services map (DS3), Metrics is each service's page, and Settings has a URL
                          per section (mock 6) */}
                      <Route path="/approvals" element={<Navigate to="/decisions" replace />} />
                      <Route path="/topology" element={<Navigate to="/services?view=map" replace />} />
                      <Route path="/metrics" element={<Navigate to="/services" replace />} />
                      <Route path="/data-sources" element={<Navigate to="/settings/connect" replace />} />
                      <Route path="/llm-usage" element={<Navigate to="/settings/usage" replace />} />
                      {extensions.routes.map(route => (
                        <Route key={route.path} path={route.path} element={route.element} />
                      ))}
                      <Route path="*" element={<NotFound />} />
                    </Routes>
                  </Suspense>
                </ErrorBoundary>
              </main>
            </ContentArea>
            </div>
          </FeedProvider>
        </PageTitleProvider>
      </SidebarProvider>
    </LLMStatusProvider>
    </WriteAccessProvider>
  )
}

/** The live demo says what it is on every page (#242), with the way to run it yourself. */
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
  return (
    <div
      className="sidebar-content transition-[margin-left] duration-200 mt-10"
      style={{ marginLeft: collapsed ? 56 : 240 }}
    >
      {children}
    </div>
  )
}
