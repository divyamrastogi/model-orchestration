---
description: Show how many tokens model workers have handled vs Claude, this session and all time
---

Show the user their token-savings report for model orchestration.

1. Run:
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/usage.py" report`
2. Show the output to the user verbatim — do not summarize, reformat, or
   omit sections.
3. If the output shows no worker usage, say so plainly. If it is completely
   empty, savings reporting is disabled: the user can re-enable it by
   removing MODEL_ORCHESTRATION_SAVINGS=off (or setting it to on) in their
   settings.json "env" block.
