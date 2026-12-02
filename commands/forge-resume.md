---
description: Resume the local-forge project in this repo with the time budget it has left
---
Run this single bash command:

```bash
local-forge resume "$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
```

Report the result in one line.
