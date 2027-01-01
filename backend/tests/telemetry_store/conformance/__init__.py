"""What every agent plugin keeps to, checked on each one this server loads.

    plugins.py ──▶ the plugins: the built-in ones, installed ones (entry points), and fake_plugin.py
    traffic.py ──▶ telemetry with known answers (tests/kit), as far as it had got at some moment
    trial.py ────▶ a plugin's agents' cycles on it, each audited as the scheduler does, but none of their actions
                   announced ──▶ what they sent and what they show

    test_every_plugin.py    which plugins the suite runs on
    test_what_it_says.py    a quiet route pages nobody; a call out never "stopped"; no data is never 0;
                            an alert reaches the bell and each channel once
    test_rate_limits.py     an action past its cap never runs
    test_routes.py          its routes answer, and show a tenant nothing of another's, whose cycles ran first
    test_restart.py         an alert a channel missed reaches it after a restart
    test_pages.py           a channel that keeps an alert open gets burn alerts' events alone
    test_slo_maths.py       its budget maths read an SLO's objective, never its target: in a run on a latency
                            SLO, and in its code

A rule is one check: a ``check_...`` function, but for the routes (the sweep in tests/test_tenant_isolation_sweep.py);
the SLO maths have a second, on the code (``targets_in_plugin`` in tests/test_slo_definition_guard.py). Each runs on
every plugin and passes; and each runs on a copy of the fake plugin that breaks that rule and no other, and fails there. (One that sends an
alert again also fails after a restart, where copies count too, and one whose alert fails does wherever it alerts.)
What a plugin shows is read by the shapes the API gives out (trial.figures, trial.budgets): a figure under another
name isn't seen, so a plugin that has one tests it itself.
"""
