import type { ComponentType } from 'react'
import { BasicsSection } from './BasicsSection'
import { BudgetSection } from './BudgetSection'
import { ChartsSection } from './ChartsSection'
import { ChoiceSection } from './ChoiceSection'
import { DecisionSection } from './DecisionSection'
import { FeedbackSection } from './FeedbackSection'
import { FirstRunSection } from './FirstRunSection'
import { FormsSection } from './FormsSection'
import { ReadOnlySection } from './ReadOnlySection'
import { ReportSection } from './ReportSection'
import { TableSection } from './TableSection'
import { TabsSection } from './TabsSection'
import { TimeSection } from './TimeSection'

export interface GallerySection {
  /** Anchor and `?section=` value; the screenshot tests use it too. */
  id: string
  title: string
  lede?: string
  Component: ComponentType
}

export const SECTIONS: GallerySection[] = [
  {
    id: 'basics',
    title: 'Buttons, chips and status words',
    lede: 'One primary action per view. Destructive actions are outlined, never filled red. Counts are blue. Each status word has its own dot shape as well as its colour.',
    Component: BasicsSection,
  },
  {
    id: 'budget',
    title: 'Budget cell and metric row',
    lede: 'The same budget cell on every screen. The metric row puts the status first, and every number names its window.',
    Component: BudgetSection,
  },
  {
    id: 'table',
    title: 'Tables',
    lede: 'Sortable headers, right-aligned tabular numbers, and the row opens its page: j and k move, Enter opens. Under 560 px a table becomes a list of cards; past 200 rows only the rows in view are rendered.',
    Component: TableSection,
  },
  {
    id: 'charts',
    title: 'Status bar and time chart',
    lede: 'Sixty cells for any range, each the worst status in its slice; click one to zoom. One chart for every time series: a real time axis, gaps drawn as gaps, the unfinished bucket dashed, the target labelled, deploys as markers.',
    Component: ChartsSection,
  },
  {
    id: 'time',
    title: 'Time control',
    lede: 'One control in the top bar for every page that has time. Presets, typed ranges (3h, 2d, Oct 20 - Oct 22), live or paused, always in the URL.',
    Component: TimeSection,
  },
  {
    id: 'tabs',
    title: 'Tabs',
    lede: 'The tab is kept in the URL. Under 560 px the row scrolls sideways instead of wrapping.',
    Component: TabsSection,
  },
  {
    id: 'report',
    title: 'Day strip',
    lede: 'When something went wrong over a range, without a chart: one cell per UTC day, the day’s status. Warming-up days in the warming-up colour; no requests hatched. Read-only; the status bar is the interactive one.',
    Component: ReportSection,
  },
  {
    id: 'decision',
    title: 'Decision card',
    lede: 'What the agent wants, the evidence, and one primary action. The same card on Home and the Decisions page.',
    Component: DecisionSection,
  },
  {
    id: 'choice',
    title: 'Filters and dialogs',
    lede: 'Filter chips wrap on a narrow screen; a segmented control holds a few views of one thing. A dialog asks before a bulk action, and becomes a sheet on a phone.',
    Component: ChoiceSection,
  },
  {
    id: 'read-only',
    title: 'Read-only: the live demo and viewers',
    lede: 'Actions stay visible and clickable, and a click explains instead of failing. The live demo and a viewer differ only in the words. Reading stays open.',
    Component: ReadOnlySection,
  },
  {
    id: 'first-run',
    title: 'Setup checklist and empty state',
    lede: 'An empty state asks for data instead of reassuring.',
    Component: FirstRunSection,
  },
  {
    id: 'forms',
    title: 'Filters and form controls',
    lede: 'Filter chips narrow a list: one filter, a few values, all in view. A segmented control sets one setting that applies at once.',
    Component: FormsSection,
  },
  {
    id: 'feedback',
    title: 'Banners and toasts',
    lede: 'A banner states a lasting condition on the page it affects. A toast confirms something you just did, with Undo where it can.',
    Component: FeedbackSection,
  },
]
