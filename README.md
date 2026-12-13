<div align="center">

# 🔥 forge

**One prompt in. A tested product out. On your own machine.**

forge turns a product idea into working, tested software with a local LLM.<br>
It plans, writes tests first, builds one small task at a time, fixes its own failures, and keeps going for hours.

[![CI](https://github.com/MBerguer/forge/actions/workflows/ci.yml/badge.svg)](https://github.com/MBerguer/forge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen)](#install)
[![100% local](https://img.shields.io/badge/runs-100%25%20local-8A2BE2)](#requirements)
[![MCP](https://img.shields.io/badge/MCP-server-black)](#mcp-server)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-ff69b4.svg)](CONTRIBUTING.md)

[Quickstart](#quickstart) · [How it works](#how-it-works) · [Results](#results) · [Pick a model](#pick-a-model) · [FAQ](#faq) · [Contributing](CONTRIBUTING.md)

<img src="docs/img/graph.png" alt="forge dashboard: the task graph of a run, with tasks split into smaller steps" width="100%">

</div>

```text
/forge build a URL shortener API in Go with click stats, give it 6 hours
```

```text
[start] project url-shortener · stack go · 6.0 h
  ok  llm worker: http://127.0.0.1:1234/v1 qwen/qwen4-35b-a3b
  ok  toolchain go: go version go1.25.6 darwin/arm64
  ok  python3 (acceptance harness): Python 3.11.10
[forge:plan] Stack: go
[forge:plan] Created 5 tasks in 43.88s -> .forge/tasks.json
[forge:qa] 25 acceptance tests in 3 file(s)
...
```

## Why forge

Frontier models can one-shot a small app. Local models cannot, but they can work all night for free if something keeps them on track. forge is that something:

- 🧩 **Small tasks with fresh context.** Each task sees the contract, its own files and the real code of its dependencies. A 35B local model stays fast and sharp at hour 15.
- 🧪 **Tests first, from a separate role.** A QA role writes black-box acceptance tests before any code exists. Workers can never edit them, so the score cannot be faked.
- ⚖️ **Tests are the only judge.** Every task owns a test. After each task a gate runs the full suite with the toolchain (`go test ./...`, `cargo test`, `node --test`, pytest). Skipped tests and "server not reachable" count as failures.
- 🩺 **It fixes itself.** Every failure gets a diagnosis, and each diagnosis gets its own fix: repair the test, rewrite the task, or split it into smaller steps. The diagnosis uses evidence: if the same error comes back after the code changed, and again with the code removed, the code is not the cause, so forge repairs the check. When every fix fails and time is left, the Architect re-plans that part with a new approach.
- 🔭 **It watches the product.** After every task it runs the black-box tests. If several tasks pass but the score does not move, it runs the real product, shows the Architect what it says, and plans the fix before building more on top.
- 🔌 **It checks the wiring.** It starts the server with a `$PORT` and runs each command the tests use. When the program says a command is unknown but the code defines it, forge shows where `main` really goes, flags duplicate dispatchers and copied files, and makes the fix prove itself by running the real program. Once wired, every later task keeps it wired.
- 🧠 **It learns.** When a task fails and then passes, forge writes a one-line lesson for that stack. When a check command was wrong, it writes a rule for the Architect. The next project starts smarter.
- 🛟 **It does not die.** All state lives in git and `.forge/`. A supervisor restarts crashes, catches stalls and retries blocked work until the time budget ends.
- 🔌 **Zero setup per project.** No config files, no flags. Say what you want and which language, in any words.

## Quickstart

```bash
curl -fsSL https://raw.githubusercontent.com/MBerguer/forge/main/install.sh | bash
local-forge doctor
```

Then, in an empty git repo, from your coding agent:

```text
/forge <your idea, in any language you like, plus "in Go" or "in Rust" and how many hours>
```

Or straight from a terminal:

```bash
mkdir my-idea && cd my-idea && git init
local-forge start --here "a habit tracker CLI in Rust, give it 4 hours"
```

The dashboard URL is printed at start. Follow along there, or with `/forge-status`.

## Works with

| Client | Slash commands | MCP server | Installed by `local-forge setup` |
| --- | :---: | :---: | :---: |
| **T3 Code** (OpenCode, Codex or Claude provider) | ✅ | ✅ | ✅ |
| **OpenCode** | ✅ | ✅ | ✅ |
| **Claude Code** | ✅ | ✅ | ✅ |
| **Codex** | ✅ | ✅ | ✅ |
| Any MCP client | | ✅ | add `python3 <forge>/forge_mcp.py` |
| Terminal | `local-forge ...` | | ✅ |

The slash commands are `/forge <idea>`, `/forge-status`, `/forge-resume` and `/forge-stop`.

## How it works

```mermaid
flowchart TD
  P["💬 Your prompt"] --> I["Intake<br/>name, stack, hours, IDEA.md"]
  I --> A["Architect<br/>SPEC, CONTRACT, task graph"]
  A --> R{"Reviewer<br/>plan vs idea"}
  R -->|"problems"| A
  R -->|"sound"| Q["QA<br/>black-box acceptance tests"]
  Q --> W["Worker<br/>one task, fresh context"]
  W --> V{"Task test<br/>+ project gate"}
  V -->|"pass"| C["git commit<br/>acceptance X/Y"]
  V -->|"fail"| D["Diagnose"]
  D -->|"broken test<br/>or same error without the code"| W
  D -->|"wrong interface"| W
  D -->|"too hard"| S["Split into<br/>smaller tasks"]
  S --> W
  D -->|"every fix failed"| P["Architect<br/>re-plans that part"]
  P --> W
  C --> M{"More tasks?"}
  M -->|"yes"| W
  M -->|"no"| F{"Acceptance<br/>tests pass?"}
  F -->|"no"| X["Fix round"]
  X --> W
  F -->|"yes"| N["🚀 Next milestone<br/>until the budget ends"]
```

| Role | Job | Guardrail |
| --- | --- | --- |
| **Intake** | Turns your words into a project name, stack, budget and `IDEA.md` | Deterministic rules win over the model for stack and hours |
| **Architect** | Writes `SPEC.md`, `CONTRACT.md` and a task graph with a test per task | Static checks reject weak tests, missing runners and oversized tasks |
| **Reviewer** | Reads the plan against the idea | Sends it back for missing features or contradictions |
| **QA** | Writes black-box tests in `acceptance/` | Tests are checked for syntax, real harness calls and no skips |
| **Worker** | Builds one task with `write_file` and `run_bash` | Can only write the files its task owns. Verify runs after every edit |
| **Gate** | Runs the whole test suite with the stack's toolchain | Fake passes count as failures |
| **Supervisor** | Owns the run for its whole budget | Crash backoff, stall watchdog, unblock and acceptance retries |

<details>
<summary><b>Supported stacks</b></summary>

| Stack | Detected from | Gate |
| --- | --- | --- |
| Go | `go.mod`, "in Go", "golang" | `go vet ./...`, `go test ./...` |
| Rust | `Cargo.toml`, "in Rust" | `cargo check`, `cargo test` |
| Python | `pyproject.toml`, `requirements.txt`, `setup.py`, "in Python" | `compileall`, then `pytest` or `unittest` |
| Node | `package.json`, "in Node" | `node --test` |
| TypeScript | `tsconfig.json`, "TypeScript" | `tsc --noEmit`, `tsx --test` |
| Java | `pom.xml`, "in Java" | `mvn compile`, `mvn test` |
| Generic | anything else | the task's own verify |

Adding a stack is one entry in `STACKS`. See [CONTRIBUTING.md](CONTRIBUTING.md#adding-a-stack).

</details>

## Results

Same idea (a looks tracker app with stats and a client book), same local model (`qwen3.8-35b-a3b-distill` on an M3 Max), two versions of the pipeline:

| | First pipeline | Current pipeline |
| --- | ---: | ---: |
| Tasks in the final graph | 57 | **6** |
| Tasks split after failing | 19 | **0** |
| Tasks blocked | 12 | **0** |
| Tests run at acceptance | a smoke test only | **38** |
| Acceptance | passed falsely | **passed, with every test** |
| Human help | several restarts and manual unblocks | **none, 67 min** |

<img src="docs/img/dashboard.png" alt="forge dashboard after a finished run: 6 of 6 tasks done, acceptance passed in 67 minutes" width="100%">

Measure it yourself on your machine and model:

```bash
local-forge bench --stacks go,python,node --hours 2
local-forge bench --report
```

The bench builds the ideas in [`bench/ideas/`](bench/ideas) on each stack and records the acceptance score, blocked tasks, splits, attempts and minutes per forge commit.

## Pick a model

forge works with any OpenAI-compatible server: LM Studio, Ollama, llama.cpp, vLLM or a hosted endpoint.

**Which local model is best for this?** That question has its own repo: [**local-multiagent-bench**](https://github.com/MBerguer/local-multiagent-bench) compares Qwen, Flint and Inkling on an M3 Max 64 GB for multi-agent coding. It covers throughput, tool calling, LM Studio settings, and the finding that shaped forge: one agent at a time with the full GPU beats parallel agents on a single machine.

Short version from that benchmark:

| Your machine | Start with |
| --- | --- |
| Apple Silicon, 64 GB | `qwen/qwen4-35b-a3b` MLX 4-bit, 64K context, `--parallel 1` (needs LM Studio MLX engine 1.16 or later) |
| A stronger model available | use it as Architect only: `FORGE_ARCHITECT_MODEL` |

## Install

**One line:**

```bash
curl -fsSL https://raw.githubusercontent.com/MBerguer/forge/main/install.sh | bash
```

**By hand:**

```bash
git clone https://github.com/MBerguer/forge.git ~/src/forge
python3 ~/src/forge/local_forge.py setup
```

`setup` links `local-forge` into `~/.local/bin` and installs the slash commands and the MCP server for every client it finds. It backs up each config file before editing it, and running it twice changes nothing.

```bash
local-forge setup --dry-run   # show what it would change
local-forge setup --remove    # undo everything
```

### Requirements

- Python 3.10+ and git. Nothing to `pip install`.
- The toolchain for the stack you ask for (`go`, `cargo`, `node`, ...).
- An OpenAI-compatible LLM server. Default: LM Studio at `http://127.0.0.1:1234/v1`. `doctor` starts LM Studio for you if it is installed and stopped.
- macOS or Linux.

### MCP server

`setup` registers it for you. To add it to any other MCP client:

```json
{ "mcpServers": { "local-forge": { "command": "python3", "args": ["/path/to/forge/forge_mcp.py"] } } }
```

| Tool | What it does |
| --- | --- |
| `forge_start(prompt)` | Intake, doctor, project, dashboard and supervisor from one prompt |
| `forge_status(project?)` | State, progress, restarts and dashboard URL |
| `forge_stop(project)` | Stops the supervisor, the run and the dashboard |
| `forge_resume(project)` | Restarts with the time budget that is left |

## Commands

| Command | What it does |
| --- | --- |
| `local-forge start [--here] "<prompt>"` | Everything from one prompt. `--dry-run` shows the config and changes nothing |
| `local-forge ps` | Every project: state, progress, dashboard |
| `local-forge stop <project>` / `resume <project>` | Stop, or continue with the budget left |
| `local-forge doctor` | Check the LLM server, toolchain, git, python3 and disk |
| `local-forge setup` | Install into OpenCode, T3 Code, Claude Code and Codex |
| `local-forge bench` | Score the pipeline on fixed ideas and stacks |
| `local-forge plan` / `run` / `status` | Low-level steps, for manual control |

## Configuration

Nothing is required. These environment variables are there when you need them:

| Variable | Default | Use |
| --- | --- | --- |
| `FORGE_API_URL` | `http://127.0.0.1:1234/v1` | LLM server for the worker |
| `FORGE_MODEL` | `qwen/qwen4-35b-a3b` | Model id on that server |
| `FORGE_API_KEY` | none | Bearer token, if the server needs one |
| `FORGE_ARCHITECT_API_URL` / `_MODEL` / `_API_KEY` | same as worker | A stronger model for planning, review and QA |
| `FORGE_HOME` | `~/.local-forge` | Project registry, lessons, bench results |
| `FORGE_PROJECTS_ROOT` | `~/src` | Where new projects go without `--here` |
| `FORGE_STALL_MINUTES` | `50` | Supervisor stall watchdog |

## What's inside a project

```text
my-idea/
├── .forge/
│   ├── IDEA.md  SPEC.md  CONTRACT.md   # what to build and the shared contract
│   ├── tasks.json                      # the task graph and each task's state
│   ├── progress.md  events.jsonl       # human log and machine log
│   └── gate.json                       # run_cmd, cli_cmd, smoke_cmd
├── acceptance/                         # black-box tests by QA (workers cannot touch)
└── ...your product, one commit per task
```

## FAQ

<details>
<summary><b>Is it really unattended?</b></summary>

Yes. The supervisor restarts the run after crashes (with backoff), detects stalls, retries blocked tasks and reruns acceptance. You can close the chat. Use `/forge-status` or the dashboard to check in.
</details>

<details>
<summary><b>How long should I give it?</b></summary>

A small API: 2 to 6 hours. A full app with several features: 12 to 24 hours. With no hours in the prompt, forge picks a budget from the size of the idea. It stops early when the product passes acceptance and the milestone audit finds nothing left to build.
</details>

<details>
<summary><b>Can I use a cloud model?</b></summary>

Yes. Point `FORGE_API_URL` (and `FORGE_API_KEY`) at any OpenAI-compatible endpoint. A common setup is a strong hosted model as Architect and a local model as Worker.
</details>

<details>
<summary><b>Will it mess up my repo?</b></summary>

With `--here` it works on a new `forge/<name>` branch and only in an empty repo, unless you pass `--force`. Every task is its own commit, so you can review or revert any step. See [SECURITY.md](SECURITY.md) for what a run can do on your machine.
</details>

<details>
<summary><b>Why not run tasks in parallel?</b></summary>

On one machine, parallel agents split the memory bandwidth and lose the prompt cache. The [benchmark](https://github.com/MBerguer/local-multiagent-bench) measured it: one agent with the full GPU produced better code, faster.
</details>

## Roadmap

- [x] One prompt to a supervised run
- [x] Black-box acceptance tests written before code
- [x] Lessons across runs
- [x] Diagnosis from evidence and re-planning of blocked work
- [x] Setup for T3 Code, OpenCode, Claude Code and Codex
- [ ] Browser end-to-end tests for web UIs
- [ ] Public bench results across models and machines
- [ ] `pipx` / `uv tool` package

Ideas welcome: [open an issue](https://github.com/MBerguer/forge/issues/new/choose).

## Related work

forge stands on good ideas from others:

- [Ralph loop](https://ghuntley.com/ralph/): a simple loop with fresh context beats one long session.
- [Effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents): a feature list with failing tests, a progress file and end-to-end checks.
- [GitHub Spec Kit](https://github.com/github/spec-kit): spec-driven development with a spec, a plan and tasks.
- [Taskmaster](https://github.com/eyaltoledano/claude-task-master): complexity scores and task expansion.

## Contributing

Bug reports with logs, new bench ideas and new stacks are the most useful contributions. Start with [CONTRIBUTING.md](CONTRIBUTING.md). Please follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

[MIT](LICENSE)

<div align="center">
<sub>Built on an M3 Max with a local model that works the night shift. If forge built something for you, a ⭐ helps others find it.</sub>
</div>
