---
description: Status of the local-forge project in this repo (supervisor, progress, dashboard)
---
Run this single bash command and do not read any source files:

```bash
local-forge ps
echo "--- THIS REPO ---"
local-forge status --dir "$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
echo "--- RECENT PROGRESS ---"
tail -n 12 .forge/progress.md 2>/dev/null || echo "(no progress yet)"
```

Summarize in at most 5 bullets: supervisor state, tasks done and total, blocked or failing tasks, last supervisor decision, dashboard URL.
