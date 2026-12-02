# Contributing to forge

Thanks for helping. forge gets better with every real run people throw at it, so bug reports with logs are as valuable as code.

## Ground rules

- **Standard library only.** forge must run anywhere Python 3.10+ runs, with nothing to install.
- **Tests decide.** Every behavior change comes with a check in `test_local_forge.py`. The LLM is scripted there, so the suite runs in about a minute with no model.
- **Measure pipeline changes.** If your change affects how runs go (prompts, splitting, gates, QA), run the bench before and after and put both tables in the PR.

## Setup

```bash
git clone https://github.com/MBerguer/forge.git
cd forge
python3 test_local_forge.py      # must end with "N/N passed"
python3 local_forge.py setup --dry-run
```

To try your branch for real, point the CLI at your clone with `python3 local_forge.py setup`, then run `local-forge start --here "<idea>"` in an empty git repo.

## Measuring a change

```bash
git checkout main && local-forge bench --stacks go,python --hours 1 --limit 2
git checkout my-branch && local-forge bench --stacks go,python --hours 1 --limit 2
local-forge bench --report --run <id>
```

The numbers that matter most: acceptance score, blocked tasks, splits and minutes. One run is noisy. Two ideas on two stacks is the smallest useful sample.

## Where things live

| File | What it does |
| --- | --- |
| `local_forge.py` | Planner, reviewer, QA, worker loop, gates, diagnosis, run loop, CLI |
| `forge_auto.py` | Intake, doctor, `start`, supervisor, `ps`, `stop`, `resume`, bench |
| `forge_quality.py` | Acceptance harness and runner, lessons |
| `forge_setup.py` | `local-forge setup` for OpenCode, T3 Code, Claude Code and Codex |
| `forge_mcp.py` | MCP server over stdio |
| `forge_dash.py`, `forge_telemetry.py`, `forge_metrics.py` | Dashboard and the data behind it |
| `bench/ideas/` | Fixed ideas used by `local-forge bench` |
| `commands/` | The `/forge` slash commands |

## Adding a stack

Add an entry to `STACKS` in `local_forge.py` with its markers, keywords, rules, verify example, test runner and gate. Add a detection check and a gate check to the tests, and a bench run on that stack to the PR.

## Commits and PRs

- Small PRs with one idea each.
- Commit messages in the form `type(scope): summary`, for example `fix(qa): count tests that never ran`.
- Fill in the PR template.

By contributing you agree that your work is released under the MIT license, and you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).
