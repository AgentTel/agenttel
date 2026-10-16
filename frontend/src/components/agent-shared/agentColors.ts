import { agentColor } from '../../agents/meta'

/** Brand colour for an agent id or type key, from the extension registry. */
export function getAgentColor(agentId: string): string {
  return agentColor(agentId)
}
