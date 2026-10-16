import { useParams } from 'react-router-dom'
import { extensions } from '@extensions'
import { AgentDetail } from './AgentDetail'

/** Each agent registers its own detail page; agents without one get the generic page. */
export function AgentDetailRouter() {
  const { agentId } = useParams<{ agentId: string }>()
  const Page = agentId ? extensions.agentPages[agentId] : undefined
  return Page ? <Page /> : <AgentDetail />
}
