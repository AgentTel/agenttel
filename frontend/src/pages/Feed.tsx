import { useCallback } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'
import { FeedProvider, useFeed } from '../contexts/FeedContext'
import { useFeedData } from '../hooks/useFeedData'
import type { FeedCardData } from '../hooks/useFeedData'
import { FeedGreeting } from '../components/feed/FeedGreeting'
import { FeedSection } from '../components/feed/FeedSection'
import { FeedCard } from '../components/feed/FeedCard'
import { FeedEmptyState } from '../components/feed/FeedEmptyState'
import { ReliabilitySnapshotCard } from '../components/feed/ReliabilitySnapshotCard'
import { CoverageGapsCard } from '../components/feed/CoverageGapsCard'
import Spinner from '../components/Spinner'

function FeedContent() {
  const feedData = useFeedData()
  const { isCardDismissed, handledForYouExpanded, setHandledForYouExpanded } = useFeed()
  const queryClient = useQueryClient()

  const approveMutation = useMutation({
    mutationFn: (id: string) => api.resolveApproval(id, true),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['approvals'] }),
  })

  const rejectMutation = useMutation({
    mutationFn: (id: string) => api.resolveApproval(id, false),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['approvals'] }),
  })

  const acceptProposalMutation = useMutation({
    mutationFn: (id: string) => api.acceptProposal(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['proposals'] }),
  })

  const handleAction = useCallback(
    (actionId: string, cardId: string) => {
      const rawId = cardId.replace(/^(approval-|proposal-|incident-)/, '')
      if (actionId === 'approve' && cardId.startsWith('approval-')) {
        approveMutation.mutate(rawId)
      } else if (actionId === 'reject' && cardId.startsWith('approval-')) {
        rejectMutation.mutate(rawId)
      } else if (actionId === 'approve' && cardId.startsWith('proposal-')) {
        acceptProposalMutation.mutate(rawId)
      }
    },
    [approveMutation, rejectMutation, acceptProposalMutation],
  )

  if (feedData.isLoading) {
    return (
      <div className="flex items-center justify-center py-32">
        <Spinner />
      </div>
    )
  }

  const visibleDecisions = feedData.needsDecision.filter(c => !isCardDismissed(c.id))
  const visibleReviews = feedData.worthReviewing.filter(c => !isCardDismissed(c.id))
  const visibleHandled = feedData.handledForYou.filter(c => !isCardDismissed(c.id))
  const handledToShow = handledForYouExpanded ? visibleHandled : visibleHandled.slice(0, 3)

  const renderCards = (cards: FeedCardData[], isHandled?: boolean) =>
    cards.map(card => <FeedCard key={card.id} card={card} onAction={handleAction} isHandled={isHandled} />)

  return (
    <div className="space-y-0">
      {/* Greeting */}
      <FeedGreeting
        userName="Team"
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
        icon={<span>&#128308;</span>}
        title="Needs Your Decision"
        count={visibleDecisions.length}
        colorClass="text-red-600"
        emptyState={<FeedEmptyState variant="no-decisions" />}
      >
        {renderCards(visibleDecisions)}
      </FeedSection>

      {/* Worth Reviewing */}
      <FeedSection
        icon={<span>&#128992;</span>}
        title="Worth Reviewing"
        count={visibleReviews.length}
        colorClass="text-amber-600"
      >
        {renderCards(visibleReviews)}
      </FeedSection>

      {/* Handled For You */}
      <FeedSection
        icon={<span>&#9989;</span>}
        title="Handled For You"
        count={visibleHandled.length}
        colorClass="text-green-600"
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
          icon={<span>&#128202;</span>}
          title="Reliability Snapshot"
          count={1}
          colorClass="text-primary-600"
        >
          <ReliabilitySnapshotCard snapshot={feedData.reliabilitySnapshot} />
        </FeedSection>
      )}

      {/* Coverage Gaps */}
      {feedData.coverageGaps.length > 0 && (
        <FeedSection
          icon={<span>&#9888;&#65039;</span>}
          title="Coverage Gaps"
          count={feedData.coverageGaps.length}
          colorClass="text-amber-600"
        >
          <CoverageGapsCard gaps={feedData.coverageGaps} />
        </FeedSection>
      )}
    </div>
  )
}

export default function Feed() {
  return (
    <FeedProvider>
      <div className="max-w-3xl mx-auto px-4 py-6">
        <FeedContent />
      </div>
    </FeedProvider>
  )
}
