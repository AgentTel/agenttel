import { Banner } from '../../Banner'
import { Button } from '../../Button'
import { toastDone, toastFailed } from '../../toast'
import { Demo, Row } from '../Demo'

export function FeedbackSection() {
  return (
    <Demo label="Banners and toasts">
      <div className="grid gap-2.5">
        <Banner title="Rules mode.">
          Agents propose SLOs, track budgets, warn on burn and answer set questions in chat using built-in rules. Add
          an LLM key in Settings to let them explain their reasoning and answer any question in chat.
        </Banner>
        <Banner tone="info" title="Live demo." action={<Button size="sm">Run it yourself</Button>}>
          Read-only, with sample traffic and no LLM key; the data resets every night.
        </Banner>
        <Banner tone="warn" title="The telemetry store has 4.5 days of history.">
          Budgets on this page are measured over what&apos;s there, not the full 30 days.
        </Banner>
      </div>
      <Row className="mt-3">
        <Button onClick={() => toastDone('Accepted 2 SLOs for checkout', { undo: () => toastDone('Undone') })}>
          Show a toast with Undo
        </Button>
        <Button onClick={() => toastFailed("Couldn't accept the SLOs", 'The server is unreachable. Try again.')}>
          Show a failure
        </Button>
      </Row>
    </Demo>
  )
}
