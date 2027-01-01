# Labelled cases for calibrating the eval judge

Each `*.jsonl` file here holds cases a person judged, one JSON object a line (blank lines and lines
starting `//` are skipped). `test_judge_calibration.py` (marked `eval`, so it calls a real model)
judges each with `judges.ModelJudge` and reports how often it agrees with the person, per dimension.

| Field | What it holds |
|---|---|
| `dimension` | The dimension's name, as `grading.py` names it (`agrees with the decision`) |
| `rubric` | The rubric the judge is given, as `grading.py` builds it for that case |
| `scenario` | The scenario's description |
| `agent_input` | What the agent was given, as the judge sees it |
| `agent_output` | What the agent wrote, as the judge sees it |
| `label` | `pass` or `fail`, as the person judged it against the rubric |
| `labelled_by` | Who labelled it |
| `note` | Optional: why, where it was close |

Label the agents' real words, from eval runs (`results/trials.json` has each verdict and its reason),
not words written to fit a label. None are here yet.
