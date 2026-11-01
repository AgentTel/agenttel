import { BudgetCell } from '../../BudgetCell'
import { Coverage, Metric, MetricRow } from '../../MetricRow'
import { StatusPill } from '../../Pill'
import { Demo } from '../Demo'

export function BudgetSection() {
  return (
    <>
      <Demo label="Budget cell · the five states">
        <div className="grid gap-2.5 text-[13px]">
          <BudgetCell status="healthy" remaining={0.749} windowDays={30} />
          <BudgetCell status="at_risk" remaining={0.142} windowDays={30} />
          <BudgetCell status="breached" remaining={-0.08} windowDays={30} />
          <BudgetCell status="warming_up" remaining={0.96} windowDays={30} warmingUpHours={9.4} />
          <BudgetCell status="no_data" remaining={null} windowDays={30} />
        </div>
      </Demo>
      <Demo label="Metric row · answer first">
        <MetricRow>
          <Metric label="Status" value={<StatusPill status="healthy" />} detail="No burn alerts firing" />
          <Metric label="SLI, 30-day window" value="99.47%" compare="vs 97.89%" detail="Within target" />
          <Metric
            label="Budget left"
            value="74.9%"
            tone="ok"
            detail={
              <Coverage explanation="The telemetry store holds 4.5 days of history for this SLO. Older requests aren't counted.">
                Measured over the last 4.5 of 30 days
              </Coverage>
            }
          />
          <Metric label="Burn, last 1 h" value="0.17×" detail="Runs out: not at this rate" />
        </MetricRow>
      </Demo>
      <Demo label="Metric row · three cells (a latency SLO)">
        <MetricRow>
          <Metric label="Status" value={<StatusPill status="healthy" />} detail="Within target" />
          <Metric label="Under 725 ms, 30-day window" value="99.68%" compare="vs 99%" detail="Within objective · p99, last hour 659 ms" />
          <Metric label="Hours over target, 30-day window" value="2" compare="of 96 h" detail="Measured over the last 4 of 30 days" />
        </MetricRow>
      </Demo>
    </>
  )
}
