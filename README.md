# forge

Give it one prompt with a product idea. A local LLM plans the product, writes it, tests it, and keeps improving it for hours. Everything runs on your own machine.

```
/forge I want this in Go: an app to track my looks (nails, hair, lips, clothes) with photos ...
```

forge reads the prompt and picks a project name, a language stack and a time budget. It checks the machine, creates a `forge/<name>` branch in the current repo and opens a live dashboard. A supervisor then keeps the run alive until the budget ends or the product passes its acceptance tests.

It is plain Python 3 with the standard library only. You need an OpenAI-compatible LLM server: LM Studio, Ollama, llama.cpp or any other.

## How it works

```mermaid
flowchart TD
  P["Your prompt"] --> I["Intake: name, stack, hours, IDEA.md"]
  I --> A["Architect: SPEC, CONTRACT, task graph"]
  A --> R["Reviewer: checks the plan against the idea"]
  R -->|problems| A
  R --> Q["QA: black-box acceptance tests, written before any code"]
  Q --> W["Worker: one small task, fresh context"]
  W --> V{"Task test + project gate"}
  V -->|pass| C["git commit, acceptance score X/Y"]
  V -->|fail| D["Diagnose: repair the test, rewrite, or split the task"]
  D --> W
  C --> M{"All tasks done?"}
  M -->|no| W
  M -->|yes| F{"Acceptance tests pass?"}
  F -->|no| X["Fix round: new tasks from the failures"]
  X --> W
  F -->|yes| N["Next milestone, until the budget ends"]
```

The main ideas:

- **Small tasks, fresh context.** Each task gets the contract, its own files and the real code of its dependencies. A small local model stays fast and accurate for many hours.
- **Tests decide.** Every task owns a test file, and its `verify_cmd` runs that file with the stack's test runner. After each task a project gate runs the full test suite with the toolchain itself (`go test ./...`, `cargo test`, `node --test`, pytest). Fake passes such as skipped tests or "server not reachable" count as failures.
- **Acceptance tests come first.** A separate QA role writes black-box tests in `acceptance/` from the spec. They start the real app with `run_cmd` on a free port and talk to it over HTTP or the CLI. Workers can never edit them.
- **Failures are diagnosed.** Each failure is classed as a broken test, a timeout, a missing dependency, an interface mismatch or a logic error. Each class has its own fix: repair the test, rewrite the task, or split it into smaller steps.
- **It learns.** When a task fails and then passes, forge keeps a one-line lesson per stack in `~/.local-forge/lessons/`. Later plans and workers read these lessons.
- **It survives.** All state lives in `.forge/` and git. The supervisor restarts crashed runs with backoff, detects stalls, and retries blocked tasks.

Supported stacks: Go, Rust, Python, Node (JS and TS) and Java, plus a generic mode. forge detects the stack from the files in the repo or from the language you name in the prompt.

## Requirements

- Python 3.10 or newer, and git
- The toolchain of the stack you ask for (go, cargo, node, ...)
- An OpenAI-compatible LLM server. Default: LM Studio at `http://127.0.0.1:1234/v1`
- A capable coding model. forge was tuned with `qwen3.8-35b-a3b-distill` (Q4_K_M, 64K context) on an M3 Max with 64 GB, at about 45 tok/s.

## Install

```bash
git clone https://github.com/MBerguer/forge.git ~/src/forge
ln -s ~/src/forge/local_forge.py ~/.local/bin/local-forge   # any folder on your PATH
local-forge doctor
```

`doctor` checks the LLM server, the toolchain, git, python3 and disk space. If LM Studio is installed but stopped, doctor starts it.

### Slash commands (OpenCode, T3 Code, Claude Code)

```bash
cp ~/src/forge/commands/*.md ~/.config/opencode/commands/   # OpenCode and T3 Code
cp ~/src/forge/commands/*.md ~/.claude/commands/            # Claude Code
```

This gives you `/forge <idea>`, `/forge-status`, `/forge-resume` and `/forge-stop`.

### MCP server (optional)

```bash
claude mcp add --scope user local-forge -- python3 ~/src/forge/forge_mcp.py
```

Tools: `forge_start`, `forge_status`, `forge_stop`, `forge_resume`.

## Use

From a chat client:

```
/forge build a URL shortener API in Rust, give it 6 hours
```

From a terminal, inside the repo you want to build in:

```bash
local-forge start --here "build a URL shortener API in Rust, give it 6 hours"
local-forge start --here --dry-run "..."   # show the config it would use and change nothing
local-forge ps                             # every project: state, progress, dashboard
local-forge stop <project>
local-forge resume <project>
```

Without `--here`, forge creates a new project folder. The dashboard URL is printed at start (port 8765 or the next free port). It shows the task graph, the timeline, tokens per second, the acceptance score and the pipeline signals.

Lower-level commands for manual control:

```bash
local-forge plan --dir . --idea IDEA.md --stack go
local-forge run --dir . --hours 15 --continuous --prevent-sleep
local-forge status --dir .
```

## Configuration

Everything has a default, so you only set what you need:

| Variable | Default | Use |
| --- | --- | --- |
| `FORGE_API_URL` | `http://127.0.0.1:1234/v1` | LLM server for the worker |
| `FORGE_MODEL` | `qwen3.8-35b-a3b-distill` | Model id on that server |
| `FORGE_API_KEY` | (none) | Bearer token, if the server needs one |
| `FORGE_ARCHITECT_API_URL`, `FORGE_ARCHITECT_MODEL`, `FORGE_ARCHITECT_API_KEY` | same as worker | A stronger model for planning, review and QA |
| `FORGE_HOME` | `~/.local-forge` | Project registry, lessons and bench results |

## Measure changes

```bash
local-forge bench --stacks go,python --hours 2
local-forge bench --report
```

The bench builds every idea in `bench/ideas/` on each stack. It records the acceptance score, blocked tasks, splits, attempts and minutes in `~/.local-forge/bench/results.jsonl`, tagged with the forge commit, so you can compare pipeline versions.

## Tests

```bash
python3 test_local_forge.py
```

The suite has 84 checks and needs no LLM: the model calls are scripted.

## Background

forge started inside [local-multiagent-bench](https://github.com/MBerguer/local-multiagent-bench), a benchmark of local models for multi-agent coding on Apple Silicon. That benchmark explains the main choices here: one task at a time with the full GPU, fresh context per task, and tests as the only judge.

## License

MIT
