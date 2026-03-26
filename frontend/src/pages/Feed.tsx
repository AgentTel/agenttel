import { useCallback, useEffect, useRef } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { ArrowRight } from 'lucide-react'
import { LayoutGroup } from 'motion/react'
import { api } from '../api/client'
import { useFeed } from '../contexts/FeedContext'
import { useFeedData } from '../hooks/useFeedData'
import { useDemoMode } from '../hooks/useDemoMode'
import type { FeedCardData } from '../hooks/useFeedData'
import { useAuth } from '../auth/useAuth'
import { useChatPanel } from '../contexts/ChatPanelContext'
import { useWebSocket } from '../hooks/useWebSocket'
import { FeedGreeting } from '../components/feed/FeedGreeting'
import { FeedSection } from '../components/feed/FeedSection'
import { FeedCard } from '../components/feed/FeedCard'
import { FeedEmptyState } from '../components/feed/FeedEmptyState'
import { ReliabilitySnapshotCard } from '../components/feed/ReliabilitySnapshotCard'
import { CoverageGapsCard } from '../components/feed/CoverageGapsCard'
import { Spinner } from '../components/Spinner'

function DemoModeBanner() {
  return (
    <div className="mb-4 rounded-lg border-2 border-amber-300 bg-amber-50 px-4 py-3 flex items-center justify-between">
      <div className="flex items-center gap-2">
        <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-md bg-amber-200 text-amber-800 text-xs font-bold uppercase tracking-wide">
          Demo Mode
        </span>
        <span className="text-sm text-amber-800">
          This is sample data showcasing AgentTel capabilities.
        </span>
      </div>
      <Link
        to="/data-sources"
        className="text-sm font-medium text-amber-800 hover:text-amber-900 flex items-center gap-1 transition-colors"
      >
        Connect your services
        <ArrowRight className="w-3.5 h-3.5" />
      </Link>
    </div>
  )
}

function FeedContent() {
  const { isDemoMode, demoFeedData } = useDemoMode()
  const liveFeedData = useFeedData()
  const feedData = isDemoMode && demoFeedData ? demoFeedData : liveFeedData
  const { isCardDismissed, dismissCard, handledForYouExpanded, setHandledForYouExpanded } = useFeed()
  const { user } = useAuth()
  const chatPanel = useChatPanel()
  const queryClient = useQueryClient()
  const { lastEvent } = useWebSocket()
  const prevEventRef = useRef(lastEvent)

  // React to WebSocket events: invalidate caches + show toast
  useEffect(() => {
    if (!lastEvent || lastEvent === prevEventRef.current) return
    prevEventRef.current = lastEvent

    const eventType = lastEvent.type
    if (eventType === 'incident_detected') {
      queryClient.invalidateQueries({ queryKey: ['incidents'] })
      const title = (lastEvent.data as Record<string, unknown>).title ?? 'New incident'
      toast.warning(`New incident detected: ${title}`)
    } else if (eventType === 'approval_requested') {
      queryClient.invalidateQueries({ queryKey: ['approvals'] })
      const action = (lastEvent.data as Record<string, unknown>).action_type ?? 'Action'
      toast.info(`Approval requested: ${action}`)
    } else if (eventType === 'incident_resolved') {
      queryClient.invalidateQueries({ queryKey: ['incidents'] })
      queryClient.invalidateQueries({ queryKey: ['audit'] })
      toast.success('Incident resolved')
    } else if (eventType === 'approval_resolved') {
      queryClient.invalidateQueries({ queryKey: ['approvals'] })
      queryClient.invalidateQueries({ queryKey: ['audit'] })
      toast.success('Approval resolved')
    }
  }, [lastEvent, queryClient])

  const approveMutation = useMutation({
    mutationFn: (id: string) => api.resolveApproval(id, true),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['approvals'] })
      toast.success('Approved successfully')
    },
    onError: () => toast.error('Failed to approve'),
  })

  const rejectMutation = useMutation({
    mutationFn: (id: string) => api.resolveApproval(id, false),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['approvals'] })
      toast.success('Rejected')
    },
    onError: () => toast.error('Failed to reject'),
  })

  const acceptProposalMutation = useMutation({
    mutationFn: (id: string) => api.acceptProposal(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['proposals'] })
      toast.success('SLO proposal accepted')
    },
    onError: () => toast.error('Failed to accept proposal'),
  })

  const acknowledgeIncidentMutation = useMutation({
    mutationFn: (id: string) => api.updateIncidentStatus(id, 'acknowledged'),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['incidents'] })
      toast.success('Incident acknowledged')
    },
    onError: () => toast.error('Failed to acknowledge incident'),
  })

  const escalateIncidentMutation = useMutation({
    mutationFn: (id: string) => api.updateIncidentStatus(id, 'escalated'),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['incidents'] })
      toast.success('Incident escalated')
    },
    onError: () => toast.error('Failed to escalate incident'),
  })

  const handleAction = useCallback(
    (actionId: string, cardId: string) => {
      // In demo mode, show animations but don't call real APIs
      if (isDemoMode) {
        if (actionId === 'expand') return // handled by card
        toast.success('Demo: action simulated successfully')
        return
      }

      const rawId = cardId.replace(/^(approval-|proposal-|incident-|audit-)/, '')

      // Approval actions
      if (actionId === 'approve' && cardId.startsWith('approval-')) {
        approveMutation.mutate(rawId)
      } else if (actionId === 'reject' && cardId.startsWith('approval-')) {
        rejectMutation.mutate(rawId)
      } else if (actionId === 'details' && cardId.startsWith('approval-')) {
        // Navigate handled by layer2Link
      }
      // Proposal actions
      else if (actionId === 'approve' && cardId.startsWith('proposal-')) {
        acceptProposalMutation.mutate(rawId)
      } else if (actionId === 'adjust' && cardId.startsWith('proposal-')) {
        // Open SLO impact calculator - navigate to SLO detail
        window.location.href = `/slos?tab=proposals&highlight=${rawId}`
      } else if (actionId === 'dismiss' && cardId.startsWith('proposal-')) {
        // 7-day snooze
        dismissCard(cardId, 7 * 24 * 60)
        toast.info('Snoozed for 7 days')
      }
      // Incident actions
      else if (actionId === 'acknowledge' && cardId.startsWith('incident-')) {
        acknowledgeIncidentMutation.mutate(rawId)
      } else if (actionId === 'escalate' && cardId.startsWith('incident-')) {
        escalateIncidentMutation.mutate(rawId)
      } else if (actionId === 'rollback' && cardId.startsWith('incident-')) {
        // Trigger agent action for rollback
        toast.info('Agent is executing the recommended action...')
        acknowledgeIncidentMutation.mutate(rawId)
      } else if (actionId === 'expand') {
        // Toggle expand handled by card itself
      }
      // Verification actions
      else if (actionId === 'confirm') {
        dismissCard(cardId)
        toast.success('Confirmed')
      }
    },
    [isDemoMode, approveMutation, rejectMutation, acceptProposalMutation, acknowledgeIncidentMutation, escalateIncidentMutation, dismissCard],
  )

  if (feedData.isLoading) {
    return (
      <div className="flex items-center justify-center py-32">
        <Spinner />
      </div>
    )
  }

  // Get user's first name for greeting
  const userName = user?.username?.split(/[\s@]/)[0] || 'Team'

  const visibleDecisions = feedData.needsDecision.filter(c => !isCardDismissed(c.id))
  const visibleReviews = feedData.worthReviewing.filter(c => !isCardDismissed(c.id))
  const visibleHandled = feedData.handledForYou.filter(c => !isCardDismissed(c.id))
  const handledToShow = handledForYouExpanded ? visibleHandled : visibleHandled.slice(0, 3)

  const renderCards = (cards: FeedCardData[], isHandled?: boolean) =>
    cards.map(card => <FeedCard key={card.id} card={card} onAction={handleAction} isHandled={isHandled} />)

  // Suggested chat questions when no decisions needed
  const chatSuggestions = [
    'What happened overnight?',
    "How's my reliability trending?",
    'Any services at risk?',
  ]

  return (
    <LayoutGroup>
    <div className="space-y-0">
      {/* Demo mode banner */}
      {isDemoMode && <DemoModeBanner />}

      {/* Greeting */}
      <FeedGreeting
        userName={userName}
        agentCount={feedData.reliabilitySnapshot?.agentCount ?? 0}
        serviceCount={
          (feedData.reliabilitySnapshot?.serviceHealthy ?? 0) +
          (feedData.reliabilitySnapshot?.serviceWarning ?? 0) +
          (feedData.reliabilitySnapshot?.serviceDegraded ?? 0)
        }
        reliabilityScore={feedData.reliabilitySnapshot?.score ?? 0}
        reliabilityGrade={feedData.reliabilitySnapshot?.grade ?? 'N/A'}
      />

      {/* Needs Your Decision */}
      <FeedSection
        id="needs-decision"
        icon={<span>&#128308;</span>}
        title="Needs Your Decision"
        count={visibleDecisions.length}
        colorClass="text-red-600"
        emptyState={
          <div>
            <FeedEmptyState variant="no-decisions" />
            {/* Suggested chat questions */}
            <div className="mt-4 text-center">
              <p className="text-xs text-[var(--color-text-tertiary)] mb-2">Ask your agents:</p>
              <div className="flex flex-wrap justify-center gap-2">
                {chatSuggestions.map(q => (
                  <button
                    key={q}
                    onClick={() => chatPanel.open({ page: 'feed', prefill: q })}
                    className="text-xs px-3 py-1.5 rounded-full bg-[var(--color-bg-tertiary)] text-primary-600 hover:bg-primary-50 hover:text-primary-700 transition-colors border border-[var(--color-border-primary)]"
                  >
                    {q}
                  </button>
                ))}
              </div>
            </div>
          </div>
        }
      >
        {renderCards(visibleDecisions)}
      </FeedSection>

      {/* Worth Reviewing */}
      <FeedSection
        id="worth-reviewing"
        icon={<span>&#128992;</span>}
        title="Worth Reviewing"
        count={visibleReviews.length}
        colorClass="text-amber-600"
      >
        {renderCards(visibleReviews)}
      </FeedSection>

      {/* Handled For You */}
      <FeedSection
        id="handled-for-you"
        icon={<span>&#9989;</span>}
        title="Handled For You"
        count={visibleHandled.length}
        colorClass="text-green-600"
        defaultShowCount={3}
        showAllLabel={`Show all ${visibleHandled.length} handled items`}
        emptyState={<FeedEmptyState variant="no-handled" />}
      >
        {renderCards(handledToShow, true)}
        {visibleHandled.length > 3 && (
          <button
            onClick={() => setHandledForYouExpanded(!handledForYouExpanded)}
            className="text-xs text-primary-600 hover:text-primary-700 flex items-center gap-1 mx-auto pt-2 transition-colors"
          >
            {handledForYouExpanded
              ? 'Show less'
              : `Show all (${visibleHandled.length})`}
            <span className={handledForYouExpanded ? 'rotate-180 inline-block' : 'inline-block'}>&darr;</span>
          </button>
        )}
      </FeedSection>

      {/* Reliability Snapshot */}
      {feedData.reliabilitySnapshot && (
        <FeedSection
          id="reliability-snapshot"
          icon={<span>&#128202;</span>}
          title="Reliability Snapshot"
          count={1}
          colorClass="text-primary-600"
        >
          <ReliabilitySnapshotCard
            snapshot={feedData.reliabilitySnapshot}
            agentRoi={feedData.agentRoi}
            secondaryMetrics={feedData.secondaryMetrics}
          />
        </FeedSection>
      )}

      {/* Coverage Gaps */}
      {feedData.coverageGaps.length > 0 && (
        <FeedSection
          id="coverage-gaps"
          icon={<span>&#9888;&#65039;</span>}
          title="Coverage Gaps"
          count={feedData.coverageGaps.length}
          colorClass="text-amber-600"
        >
          <CoverageGapsCard gaps={feedData.coverageGaps} />
        </FeedSection>
      )}
    </div>
    </LayoutGroup>
  )
}

export function Feed() {
  return (
    <div className="max-w-3xl mx-auto px-4 py-6">
      <FeedContent />
    </div>
  )
}
