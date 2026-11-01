import { useParams } from 'react-router-dom'
import { extensions } from '@extensions'
import { agentLabel } from '../agents/meta'
import { useSetPageLabel } from '../components/layout/PageTitleContext'
import { useAgents } from '../hooks/useAgents'
import { AgentDetail } from './AgentDetail'
import { NotFound } from './NotFound'

/**
 * Each agent registers its own detail page; agents without one get the generic page.
 * The breadcrumb names the agent as the API does, on every one of those pages.
 */
export function AgentDetailRouter() {
  const { agentId } = useParams<{ agentId: string }>()
  const agents = useAgents()
  const Page = agentId ? extensions.agentPages[agentId] : undefined
  useSetPageLabel(agents.data?.find(a => a.id === agentId)?.name ?? agentLabel(agentId ?? '', 'Agent'))
  if (agents.data && !agents.data.some(a => a.id === agentId)) {
    return <NotFound message={`There's no agent called "${agentId}"`} />
  }
  return Page ? <Page /> : <AgentDetail />
}
