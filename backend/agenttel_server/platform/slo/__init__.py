"""SLO maths and reads over the telemetry store's SLI series.

    definition.py  what a kind of SLO counts as bad, and what it may be set to
    windows.py  pure maths: burn rate, budget, multiwindow alerts, status
    reads.py    batched reads: windows, burn series, hourly SLI, baselines
    measure.py  an SLO's budget and burn alerts as of now
    charts.py   what the SLO page draws over time: chart series, budget history
    proposals.py  a proposal's data hours, hourly backtest (met_pct) and risk

Shared by the SLO and Error Budget agents and the SLO API (runtime spec §5.3).
"""
