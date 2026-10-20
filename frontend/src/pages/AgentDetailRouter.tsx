import { useParams } from 'react-router-dom'
import { extensions } from '@extensions'
import { useAgents } from '../hooks/useAgents'
import { AgentDetail } from './AgentDetail'
import { NotFound } from './NotFound'

/** Each agent registers its own detail page; agents without one get the generic page. */
export function AgentDetailRouter() {
  const { agentId } = useParams<{ agentId: string }>()
  const agents = useAgents()
  const Page = agentId ? extensions.agentPages[agentId] : undefined
  if (agents.data && !agents.data.some(a => a.id === agentId)) {
    return <NotFound message={`There's no agent called "${agentId}"`} />
  }
  return Page ? <Page /> : <AgentDetail />
}
