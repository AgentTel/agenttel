"""What tests share: traffic with known answers, the three stores, and stand-ins for the channels.

    scenarios.py   builder(now, tenant) ──▶ Scenario: spans, metric points and the facts they add up to
                                                │ stores.write
                                                ▼
    stores.py      each_store ──────────▶ memory | Postgres | ClickHouse, behind the proxy the app reads through
                                                │ the reads under test, as of scenario.now
                                                ▼
                                          compared with scenario.facts

    receivers.py   an agent's alert ──▶ the real send_alert ──▶ receivers: what each Slack, webhook
                                                                and email channel was sent, once or not

    pager.py       a channel type that keeps an alert open ──▶ the alert events it took, and any message it was handed

Plain modules with no tests in them. A test that uses ``each_store`` lives under ``tests/telemetry_store/``,
whose conftest has the ClickHouse it runs on.
"""
