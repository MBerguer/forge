---
description: Stop the local-forge project in this repo (supervisor, run and dashboard)
---
Run this single bash command:

```bash
local-forge stop "$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
```

Report the result in one line.
