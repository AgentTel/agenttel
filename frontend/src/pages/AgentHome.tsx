import { useState, useMemo, useCallback } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { useAgents } from '../hooks/useAgents'
import { useServices } from '../hooks/useServices'
import { useSlos, useSloBudgets } from '../hooks/useSlos'
import { extensions } from '@extensions'
import { useAlertRuleCount, useIncidentList } from '../extensions/data'
import { useHealthScores } from '../hooks/useMetrics'
import { useFeedData } from '../hooks/useFeedData'
import { useWebSocket } from '../hooks/useWebSocket'
import { useDismissedCards } from '../hooks/useDismissedCards'
import { api } from '../api/client'
import { AgentPulseBar } from '../components/home/AgentPulseBar'
import { AgentFleetColumn } from '../components/home/AgentFleetColumn'
import { AttentionColumn } from '../components/home/AttentionColumn'
import type { ActivityItem } from '../components/home/LiveActivityStream'
import type { FeedCardData } from '../hooks/useFeedData'
import type { HomeBudget } from '../extensions/types'

export function AgentHome() {
  const agents = useAgents()
  const services = useServices()
  const slos = useSlos({ refetchInterval: 30_000 })
  const incidents = useIncidentList(undefined, { refetchInterval: 15_000 })
  const healthScores = useHealthScores()
  const feedData = useFeedData()
  const ws = useWebSocket()
  const { dismiss, restore, isDismissed, getDismissedAt } = useDismissedCards()

  const agentList = useMemo(() => agents.data ?? [], [agents.data])
  const serviceList = useMemo(() => services.data ?? [], [services.data])
  const sloList = useMemo(() => slos.data ?? [], [slos.data])
  const incidentList = useMemo(() => incidents.data ?? [], [incidents.data])

  // Fetch SLO budgets for ErrorBudgetAgentCard
  const sloBudgetQueries = useSloBudgets(sloList.map(s => s.id))
  const sloBudgets = useMemo(() => {
    const result: HomeBudget[] = []
    for (const q of sloBudgetQueries) {
      if (q.data?.budget) {
        result.push({
          slo_id: q.data.slo.id,
          remaining_pct: q.data.budget.budget_remaining * 100,
          burn_rate: q.data.budget.burn_rate,
          warming_up: q.data.budget.warming_up,
        })
      }
    }
    return result
  }, [sloBudgetQueries])

  const ruleCount = useAlertRuleCount()

  const isLoading = agents.isLoading || services.isLoading || feedData.isLoading
  const hasError = agents.isError || services.isError || feedData.isError || slos.isError || incidents.isError
  const queryClient = useQueryClient()
  const [slideOverCard, setSlideOverCard] = useState<FeedCardData | null>(null)

  // Derived counts for AgentPulseBar
  const activeAgentCount = useMemo(
    () => agentList.filter(a => a.status === 'running').length,
    [agentList],
  )
  const errorAgentCount = useMemo(
    () => agentList.filter(a => a.status === 'error').length,
    [agentList],
  )

  // Derive reliability for pulse bar
  const reliabilityPct = feedData.reliabilitySnapshot?.score ?? 0
  const gapCount = feedData.coverageGaps.length

  // Merge historical recent_actions from all agents with real-time WS events
  const activities = useMemo<ActivityItem[]>(() => {
    // Historical actions from all agents
    const historical: ActivityItem[] = agentList.flatMap(a =>
      (a.recent_actions ?? []).map((action, i) => ({
        id: `hist-${a.id}-${i}`,
        agentName: a.id,
        action: String(action.description ?? action.action_type ?? ''),
        timestamp: action.created_at ?? '',
      }))
    )
    // Real-time WS events
    const realtime: ActivityItem[] = ws.events.map((evt, i) => ({
      id: `ws-${i}-${evt.timestamp}`,
      agentName: String(evt.agent_id ?? evt.type.split('_')[0] ?? 'System'),
      action: String(evt.data?.description ?? evt.type.replace(/_/g, ' ')),
      timestamp: evt.timestamp,
    }))
    // Combine, sort by time desc — no cap, ObserveTabContent shows all deduplicated entries
    return [...realtime, ...historical]
      .filter(a => a.timestamp && a.action)
      .sort((a, b) => new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime())
  }, [agentList, ws.events])

  // Filter dismissed cards from visible feed
  const visibleNeedsDecision = useMemo(
    () => feedData.needsDecision.filter(c => !isDismissed(c.id)),
    [feedData.needsDecision, isDismissed],
  )
  const visibleWorthReviewing = useMemo(
    () => feedData.worthReviewing.filter(c => !isDismissed(c.id)),
    [feedData.worthReviewing, isDismissed],
  )
  const dismissedFeedCards = useMemo(
    () => [
      ...feedData.needsDecision.filter(c => isDismissed(c.id)),
      ...feedData.worthReviewing.filter(c => isDismissed(c.id)),
    ],
    [feedData.needsDecision, feedData.worthReviewing, isDismissed],
  )

  // Feed action handler — wired to real API calls
  const handleAction = useCallback(async (actionType: string, cardId: string) => {
    // Dismiss — local only, no API call
    if (actionType === 'dismiss') {
      dismiss(cardId)
      toast.success('Dismissed. You can restore it anytime.')
      return
    }

    // Adjust on compact card — open the slide-over for that card
    if (actionType === 'adjust') {
      const allCards = [...feedData.needsDecision, ...feedData.worthReviewing]
      const targetCard = allCards.find(c => c.id === cardId)
      if (targetCard) {
        setSlideOverCard(targetCard)
      }
      return
    }

    try {
      // Card IDs follow patterns: "proposal-{id}", "approval-{id}", "incident-{id}"
      const dashIndex = cardId.indexOf('-')
      const entityType = cardId.substring(0, dashIndex)
      const entityId = cardId.substring(dashIndex + 1)

      if (entityType === 'proposal') {
        if (actionType === 'approve') {
          await api.acceptProposal(entityId)
        } else if (actionType === 'reject') {
          await api.rejectProposal(entityId, 'Rejected from Agent Home')
        }
      } else if (entityType === 'approval') {
        if (actionType === 'approve') {
          await api.resolveApproval(entityId, true)
        } else if (actionType === 'reject') {
          await api.resolveApproval(entityId, false, 'Rejected from Agent Home')
        }
      } else {
        await extensions.entityActions[entityType]?.(actionType, entityId)
      }

      // Invalidate all relevant queries so the card disappears
      queryClient.invalidateQueries({ queryKey: ['feed'] })
      queryClient.invalidateQueries({ queryKey: ['approvals'] })
      queryClient.invalidateQueries({ queryKey: ['proposals'] })
      queryClient.invalidateQueries({ queryKey: ['slos'] })
      queryClient.invalidateQueries({ queryKey: ['incidents'] })

      const messages: Record<string, string> = {
        approve: 'Approved successfully',
        reject: 'Rejected',
        acknowledge: 'Incident acknowledged',
        escalate: 'Incident escalated',
      }
      toast.success(messages[actionType] || 'Action completed')
    } catch (error) {
      toast.error('Action failed. Please try again.')
      console.error('Feed action failed:', error)
    }
  }, [queryClient, dismiss, feedData.needsDecision, feedData.worthReviewing])

  return (
    <div className="flex flex-col h-[calc(100vh-40px)]">
      {/* Zone A: Agent Pulse Bar */}
      <AgentPulseBar
        reliabilityPct={reliabilityPct}
        agentCount={agentList.length}
        activeAgentCount={activeAgentCount}
        errorAgentCount={errorAgentCount}
        serviceCount={serviceList.length}
        sloCount={sloList.length}
        ruleCount={ruleCount}
        gapCount={gapCount}
        wsEvents={ws.events}
      />

      {hasError && (
        <div className="mx-6 mt-2 p-3 rounded-lg bg-[color-mix(in_srgb,var(--color-severity-critical),transparent_90%)] border border-[color-mix(in_srgb,var(--color-severity-critical),transparent_70%)] flex items-center justify-between">
          <span className="text-sm text-[var(--color-severity-critical)]">
            Some data failed to load. Parts of this page may be incomplete.
          </span>
          <button
            onClick={() => { agents.refetch(); services.refetch(); slos.refetch(); incidents.refetch(); queryClient.invalidateQueries({ queryKey: ['incidents'] }); queryClient.invalidateQueries({ queryKey: ['approvals'] }); queryClient.invalidateQueries({ queryKey: ['proposals'] }); queryClient.invalidateQueries({ queryKey: ['audit'] }); }}
            className="text-sm font-medium text-[var(--color-severity-critical)] hover:underline"
          >
            Retry all
          </button>
        </div>
      )}

      {/* Zone B + C: Main content columns */}
      <div className="flex-1 flex flex-col-reverse lg:flex-row overflow-hidden gap-6 px-6 py-4">
        {/* Zone B: Agent Fleet Column (scrollable) */}
        <div className="w-full lg:w-[50%] xl:w-[55%] overflow-y-auto pr-0 lg:pr-2 agent-home-scrollbar">
          <AgentFleetColumn
            agents={agentList}
            services={serviceList}
            slos={sloList}
            incidents={incidentList}
            healthScores={healthScores.data ?? []}
            budgets={sloBudgets}
            isLoading={isLoading}
            isError={agents.isError}
            onRetry={() => agents.refetch()}
          />
        </div>

        {/* Zone C: Attention Column (3 fixed-height sections with independent scroll) */}
        <div className="w-full lg:w-[50%] xl:w-[45%] flex flex-col">
          <AttentionColumn
            needsDecision={visibleNeedsDecision}
            worthReviewing={visibleWorthReviewing}
            handledForYou={feedData.handledForYou}
            activities={activities}
            dismissedCards={dismissedFeedCards}
            onRestore={restore}
            getDismissedAt={getDismissedAt}
            onAction={handleAction}
            slideOverCard={slideOverCard}
            onSlideOverChange={setSlideOverCard}
            isLoading={feedData.isLoading}
            isError={feedData.isError}
            onRetry={() => { queryClient.invalidateQueries({ queryKey: ['incidents'] }); queryClient.invalidateQueries({ queryKey: ['approvals'] }); queryClient.invalidateQueries({ queryKey: ['proposals'] }); queryClient.invalidateQueries({ queryKey: ['audit'] }); }}
          />
        </div>
      </div>

      {/* Zone D: REMOVED — reliability merged into Zone A Pulse Bar */}
    </div>
  )
}
