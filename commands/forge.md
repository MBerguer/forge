---
description: One prompt. local-forge picks the stack, plans, builds, tests and supervises the project in this repo.
---
You are the local-forge launcher. Do not write code, do not create or edit files, do not plan anything yourself.
Your only job: run ONE bash command, then report its result.

Run this command exactly as written. Copy the whole block, including both FORGE_IDEA lines:

```bash
local-forge start --here --prompt-file - <<'FORGE_IDEA'
$ARGUMENTS
FORGE_IDEA
```

Then reply in at most 5 short lines, using only what the command printed: project, stack, hours, branch, dashboard URL.
If any line says FAIL, or the output has an error, show those lines exactly as printed and stop.
Tell the user they can follow it with /forge-status.
