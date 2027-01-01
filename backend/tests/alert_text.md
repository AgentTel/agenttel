# The alert-text checklist

An alert is read once, often on a phone, by someone who wasn't watching. Every alert an agent sends (its
title and body, as the bell and every channel carry them) passes this checklist. `tests/alert_text.py` checks
it (`alert_text_gaps`, `assert_alert_text`), and `tests/test_alert_text_checklist.py` reads today's SLO and Error
Budget alerts against it.

## What a message must do

1. **Name its target.** The service, the operation if there is one, and, when the figures are one SLO's, that
   SLO's target as the SLO page states it ("99.9%", "99% under 250 ms"). "Its budget" alone leaves the reader to
   guess whose. Two SLOs on one operation must read apart.
2. **State the measured span.** A budget that covers less than its SLO's window says so with the words
   `MEASURED_OVER` writes (`platform/slo/windows.py`): "62.0% of its budget left (measured over 1.1 of 30 days)".
   A burn figure gives the window it was measured over: "15× over the last hour", never a bare "15×".
3. **Give the clear time with a zone.** When it clears, the hold ends or the freeze lifts, or when it cleared:
   a clock time with its zone, right after the word for it ("clears by 15:30 UTC", "lifts at around 14:05 UTC",
   "Freeze ends: 14:05 UTC", "until 2026-12-27T14:05:00Z"). A bare "14:05" is a different time in every reader's head; "in about 2 hours"
   goes stale while the message waits unread; the time it started is not when it clears.
4. **Say what happens next.** What the agent does next, what holds until when, or what the reader should do:
   "No deploys until it's back above 15%", "Next check: 14:10 UTC", "deploy fixes only".
5. **Give its cause when there is one.** "Likely cause: a deploy of v1.2.3", in those words: "because" doesn't
   count. When the agent has no cause the message leaves the line out, and never says "Likely cause: not known yet".

And two misreadings that have reached people before, which fail on their own:

6. **Read as its state.** A message about something resolved never says it is burning. "Resolved: Checkout
   availability is burning budget fast" fails. A firing message never says resolved.
7. **Never give a spent budget a run-out time.** At 0% left the budget has run out; "runs out in 1 min", "runs
   out at 14:06 UTC" and "time to exhaustion: 1 min" are wrong at any minute.

## Using it

```python
from tests.alert_text import assert_alert_text

assert_alert_text(
    burn_alert_notice([entry], "critical"),               # (title, body), or one string
    target=("POST /pay", "checkout", "99.9%"),             # every name it must carry
    state="firing",                                        # or "resolved"
    span="1.1 of 30 days",                                 # coverage_span's words; None over the whole window
    budget_left=0.62,                                      # what it reports, 0 to 1; None if nothing
    cause=None,                                            # what the agent found, "a deploy of v1.2.3"; None if nothing
)
```

Names match whole ("99%" is not in "99.99%"), and the target's own names never count as a next step or a cause
("POST /approve" says nothing of what happens next, while "safe to deploy" still does on a service named
"deploy"). With no `budget_left`, a budget counts as spent only if the
words say so ("0% left"). A zone is UTC, GMT, an offset ("+05:30"), a zone name ("Europe/London") or a common
abbreviation ("CET", "ET").

A new message gets a test that passes the checklist. A message that can't yet pass one item gets a strict
xfail naming that gap, as `test_alert_text_checklist.py` does, so the xfail fails the day the words are fixed.
Only wording may be held back this way, never a figure.

The helper reads words, so it is a floor, not a proof: the tests of each message's figures still check that the
target, span and times it names are the right ones.
