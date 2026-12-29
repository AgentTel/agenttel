"""What every agent plugin keeps to, checked on each one this server loads.

    plugins.py ──▶ the plugins: the built-in ones, installed ones (entry points), and fake_plugin.py
    traffic.py ──▶ telemetry with known answers (tests/kit), as far as it had got at some moment
    trial.py ────▶ a plugin's agents run on it as the scheduler runs them ──▶ what they sent and what they show

    test_every_plugin.py    which plugins the suite runs on

The fake plugin keeps every rule, and there is a copy of it for each rule, which breaks that one.
"""
