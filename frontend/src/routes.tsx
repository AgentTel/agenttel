import { lazy, type ReactNode } from 'react'
import { Navigate } from 'react-router-dom'

const AgentHome = lazy(() => import('./pages/AgentHome').then(m => ({ default: m.AgentHome })))
const Decisions = lazy(() => import('./pages/Decisions').then(m => ({ default: m.Decisions })))
const Slos = lazy(() => import('./pages/Slos').then(m => ({ default: m.Slos })))
const SettingsPage = lazy(() => import('./pages/Settings').then(m => ({ default: m.Settings })))
const AgentDetail = lazy(() => import('./pages/AgentDetailRouter').then(m => ({ default: m.AgentDetailRouter })))
const Traces = lazy(() => import('./pages/Traces').then(m => ({ default: m.Traces })))
const TraceDetail = lazy(() => import('./pages/TraceDetail').then(m => ({ default: m.TraceDetail })))
const ServicesViews = lazy(() => import('./pages/ServicesViews').then(m => ({ default: m.ServicesViews })))
const ServiceDetail = lazy(() => import('./pages/ServiceDetail').then(m => ({ default: m.ServiceDetail })))
const SloDetail = lazy(() => import('./pages/SloDetail').then(m => ({ default: m.SloDetail })))
const ReliabilityReport = lazy(() => import('./pages/ReliabilityReport').then(m => ({ default: m.ReliabilityReport })))
const Notifications = lazy(() => import('./pages/Notifications').then(m => ({ default: m.Notifications })))

export interface AppRoute {
  path: string
  element: ReactNode
  /**
   * The page keeps a chart's drill-down in its URL (?drill=): a link to it holds the window's right edge from the first
   * paint, before the page's code is in (useDrillLink), and the chat starts closed on it (ChatPanelProvider).
   */
  drill?: true
}

/**
 * The signed-in app's own pages. App.tsx renders them, then the installed extensions'
 * routes, then Not Found; lib/served-paths.ts reads the same table.
 */
export const CORE_ROUTES: AppRoute[] = [
  { path: '/', element: <AgentHome /> },
  { path: '/dashboard', element: <Navigate to="/" replace /> },
  { path: '/feed', element: <Navigate to="/" replace /> },
  { path: '/report', element: <ReliabilityReport /> },
  { path: '/services', element: <ServicesViews /> },
  { path: '/services/:serviceName', element: <ServiceDetail /> },
  { path: '/slos', element: <Slos /> },
  { path: '/slos/:sloId', element: <SloDetail />, drill: true },
  { path: '/decisions', element: <Decisions /> },
  { path: '/settings', element: <Navigate to="/settings/general" replace /> },
  { path: '/settings/:section', element: <SettingsPage /> },
  { path: '/agents/:agentId', element: <AgentDetail /> },
  { path: '/traces', element: <Traces /> },
  { path: '/traces/:traceId', element: <TraceDetail /> },
  { path: '/notifications', element: <Notifications /> },
  // Old places, kept for bookmarks: Approvals is Decisions, Topology is the Services map,
  // Metrics is each service's page, and Settings has a URL per section
  { path: '/approvals', element: <Navigate to="/decisions" replace /> },
  { path: '/topology', element: <Navigate to="/services?view=map" replace /> },
  { path: '/metrics', element: <Navigate to="/services" replace /> },
  { path: '/data-sources', element: <Navigate to="/settings/connect" replace /> },
  { path: '/llm-usage', element: <Navigate to="/settings/usage" replace /> },
]

/** The pages that keep a chart's drill-down in their URL, by their paths. */
export const DRILL_PAGES = CORE_ROUTES.flatMap(route => (route.drill ? [route.path] : []))
