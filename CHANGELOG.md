# Changelog

All notable changes to forge. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [0.5.70] - 2026-12-13

### Fixed
- `cargo test | grep -Eiq ...` still hid the test output. The quiet-grep fix only matched a bare `-q`. It now also removes `q` from combined flags like `-Eiq`.

## [0.5.69] - 2026-12-13

### Fixed
- Some verify commands store the test output in a variable and print it only when the tests fail. On a pass the test result line was hidden, so forge called the pass fake and failed the task 3 times. Forge now prints the stored output right after the tests run.

## [0.5.68] - 2026-12-13

### Fixed
- Verify commands with `mktemp /tmp/x.XXXXXX.log` failed on macOS. BSD mktemp only fills the X's at the end of the template, so the first run made the literal file and every later run failed with "File exists". Forge now drops the suffix after the X's.

## [0.5.67]

### Fixed
- Dropping a duplicate task no longer creates a dependency cycle. A task that the open duplicate itself waits for now inherits the dropped task's own dependencies. Before, two tasks waited for each other, nothing could run, and the supervisor stopped with 12 tasks pending.
- Each run starts by breaking any dependency cycle among open tasks and logs `dependency_cycle_broken`.
- Tool calls that the model writes as text inside `<tool_call>` tags, in Qwen XML or JSON form, become real tool calls. With long prompts Qwen 4 writes them as text, and the server returned 0 tool calls, so the worker never edited a file.
- When a call without tools returns no text because every token went to thinking, it is sent once more with twice the token room. Before, the planner got an empty reply and could not repair or rewrite a task.

## [0.5.66]

### Changed
- The default model is now `qwen/qwen4-35b-a3b`, the MLX 4-bit build in LM Studio. It needs the LM Studio MLX engine 1.16 or later, because older engines do not know the `qwen4_moe` model type. On a 64 GB Mac it loads in 30 GiB, passes the tool-call probe and writes about 38 tokens per second.

## [0.5.65]

### Fixed
- After a failed verify, the worker's note lists each compile error with its file and line. Before, the note showed only the last 25 lines. Cargo prints errors first and warnings after, so the worker saw only warnings and its verify's "compilation failed" message.

## [0.5.64]

### Added
- Rust hints for chained comparison operators (a missing `::` before generic arguments), for iterating rusqlite `Rows`, and for a doc comment with no item under it.
- When the project gate fails, the run log and the `gate_failed` event now show the gate's error lines.

## [0.5.63]

### Fixed
- A verify that runs `cargo test`, `cargo build` or `go test` gets 360 s. Before, it was killed at 120 s while the local model loaded the machine, and a task lost 6 attempts to timeouts that its code did not cause.
- The worker gets a "verify needs this pattern" note only for greps that must match. Before, it also got the note for a negative check (`grep -q error out && exit 1`) and for a grep of the verify's own log file, so the note asked for the opposite of what the check wants.

## [0.5.62]

### Fixed
- When a verify fails and its output names no compile error, the forge runs the stack's own check and shows the worker the compiler's error lines. Before, a verify that saved cargo's output in a variable printed only "Compilation failed", and the worker tried 9 times without seeing the error.

## [0.5.61]

### Fixed
- A verify that pipes a test run into `grep -q` now shows the grep's lines and keeps the test's exit code with `set -o pipefail`. Before, the forge saw no test output and called every pass fake, and the check passed on `test result: FAILED`.
- A verify that greps for a route in a file with no router now greps the file where the routes are registered.
- A negative check such as `grep -q FAILED out && { exit 1; } || true` keeps its `|| true`. Before, the forge dropped it, so the check failed exactly when the tests passed.

## [0.5.60]

### Added
- A task that adds a route sees where the routes are registered: the file, the line and the router chain. It owns that file, and it is told to add its route there and keep the others. Before, the worker saw only the first 4000 characters of each file, so it missed a router at line 599. The plan text named main.rs, so the worker built a second router there and lost existing routes.

## [0.5.59]

### Fixed
- The route check after a task asks only for the routes that are the task's job. A route in the title belongs to the task. A route that appears only in the description belongs to the task only when no other open task has it in its title. Before, a task that only added a handler failed with NOT ROUTED for a route that the next task registers.

## [0.5.58]

### Fixed
- The E0063 fix now finds struct literals in cargo's short error format, which the gate uses. Before, the test files that needed the new field were never given to the worker, so the same error repeated for hours.
- A blocked task that duplicates open tasks goes to the one whose title is closest, so a route task goes to the task that registers the route.

### Added
- Rust hints for `query_map` on a locked connection, private functions, a router passed to `axum::serve` before `.with_state`, and unclosed braces.

## [0.5.57]

### Added
- A blocked task is dropped when another open task claims all of its routes. Its dependents now wait for that task. Before, two tasks built the same route and broke each other's code.
- Rust hints for axum 0.7 and 0.8: start the server with `axum::serve` because `axum::Server` is gone, write path parameters as `{id}`, and compare the status and the JSON body apart in tests.

## [0.5.56]

### Added
- When a gate test fails on a timeout, the failure says why: the local model slows the machine, so tests that wait 1-5 s fail at random. It asks to raise the waits and give each test its own data dir. In dealerline-5 a health test with a 1 s request timeout failed every task gate for an hour while the model was busy.

## [0.5.55]

### Fixed
- Before forge adds a build fix, it runs the gate on the same commit in a clean worktree (event `gate_env_only`). If it passes there, the code is fine and the failure comes from the project folder, so no build fix is made and open ones close. dealerline-5 made three build fixes (B12, B13, B14) for a health test that passes in a clean worktree. Each one blocked.

## [0.5.54]

### Added
- At start, forge stops programs of the project that earlier tests left running (event `strays_reaped`). Only processes whose working dir is the project, whose program is in its build output, and that are older than 10 minutes. dealerline-5 had 40 `dealerline serve` processes, some 6 days old: a test that spawns the server and panics never kills it.

## [0.5.53]

### Fixed
- A gate test that fails once and passes on a rerun counts as passed (event `flaky_gate`). In dealerline-5, B11 was a build fix for a health test with a 5 s start timeout. It passes alone and fails under load, so B11 blocked three times on code that was fine.

### Added
- When verify fails on a `grep -q PATTERN FILE`, the worker now sees which pattern is missing and the closest lines in that file. R1.1.1.1 built fine and blocked on a grep for an exact type path, with only cargo output to go on.

## [0.5.51]

### Fixed
- The ratchet counted compile errors with `cargo check`, which stops at the first target that fails. The same code gave 1 error at save and 4 after apply, so carries were judged closer than they were. The count now uses `--keep-going` and checks every target.
- The Rust gate runs `cargo check --all-targets --keep-going` first, so a worker sees every broken target at once, tests included.

## [0.5.50]

### Fixed
- A build fix task no longer fails on route checks. B10 only had to make the build green, but its text named POST /clock/advance, so it was blocked as NOT ROUTED. That route belongs to the task that adds it.

### Added
- Rust hint for E0063 (missing field in a struct literal): every literal must set the new field, tests included. The files with those literals are given to the task. E3.1.1.2.1.2 blocked three times after adding `clock` to `AppState`, because test files built `AppState` by hand.

## [0.5.49]

### Fixed
- The supervisor crash count carried over from earlier supervisors. dealerline-5 resumed with 8 of 8 crashes used, so one crash would end the run. A new supervisor now starts at 0.
- A run that finishes tasks before it crashes resets the crash count, like the unblock count.

## [0.5.48]

### Added
- At start, one small probe checks that the worker model answers with tool calls. If it never does, the worker becomes the Architect model (event `worker_no_tools`). Strand-Rust-Coder-14B made 0 tool calls in 10 bench turns and passed 0/5 tasks. The current worker passes 4/5.

## [0.5.47]

### Fixed
- A task that used every remedy but left fewer compile errors than it started with now gets up to 2 more rounds from that code (event `carry_retry`). In the dealerline-5 run a task blocked with 1 error left and its code was lost.
- A blocked task keeps its carried code. An unblock or a replan starts from it.

## [0.5.46] - 2026-12-09

### Added
- Pre-flight catches verify commands that fail whatever the code does. In dealerline-5 about a third of the failed attempts failed in the verify script itself, with code that compiled. Four new checks: the command is not valid shell (`bash -n`); a `grep -q 'error' ... && exit 1` that exits 1 when there is no error; a grep for `failures: 0`, which cargo never prints; and `cargo test --test NAME` when `tests/NAME.rs` does not exist and the task does not own it.
- Known fixes for common Rust errors. When the compiler output shows one of nine error kinds seen in forge runs (unresolved crate or module, `query_map` without `collect`, a cloned `Mutex`, a non-Sync `Connection` in axum state, a missing `Display`, type annotations, `let mut`, moved values, axum handlers with different return types), the investigation adds a one-line fix. For a missing crate the worker may also edit `Cargo.toml`. Only the hints for errors present are shown, so the prompt stays small.
- Slow model detection. forge tracks the decode speed of the model. When the median of recent calls falls under 15 tok/s, it logs `slow_llm` (at most once an hour) with the programs that use the most CPU, and writes it to progress.md. In dealerline-5 the speed fell from about 50 to 7 tok/s while other programs used 7 or more cores.

## [0.5.45] - 2026-12-09

### Added
- Ratchet for failed tasks. Before, a task that failed all its attempts was rolled back, and the tasks that replaced it (its split children, or its rewrite) started from zero. In dealerline-5 the children of a Rust task found and fixed the same compile errors again and again (a missing `chrono`, a missing `.collect()`). Now, when the failed code has at most 8 compile errors, it is saved as a patch in `.forge/carry/` and the first child (or the rewritten task) starts from it, with the remaining compile errors in its prompt. A hand-over only happens when the code has fewer errors than the code the task started from, so a chain of failures cannot pass the same broken code around. The rollback still happens, so other tasks always see a tree that builds. It works for the Rust and TypeScript stacks, which have a separate compile step. Events: `progress_carried`, `carry_applied`, `carry_dropped`.

## [0.5.44] - 2026-12-09

### Changed
- A task that only re-runs the tests now closes without a worker. The planner and the splits add tasks like "Run all test targets and confirm every test passes" or "Full acceptance regression". The gate and the acceptance suite already run after every task, so these tasks had nothing to build: in dealerline-5 one spent 16 minutes and ended blocked, and four more waited before the real features. A task counts as check-only when its title starts with verify, check, confirm, audit, review, run, validate or regression, has no work verb (fix, implement, add, wire...) before "after", "once" or "when", and has no real-program check left to prove. The run logs `check_only_closed` with the gate result.

## [0.5.43] - 2026-12-09

### Fixed
- On Python 3.12 and later, values split by the shell were not quoted inside f-strings. Python 3.12 splits an f-string into FSTRING_START, MIDDLE and END tokens, and the quoter only read STRING tokens. It now reads both.
- CI failed on every run. Besides the f-string bug, the test servers on GitHub macOS runners never listened in time: `http.server` does a slow reverse DNS lookup before it listens. The tests now skip that lookup. One failing assert also stopped the whole test file and hid the other failures; each test now reports its own FAIL, and the file exits 1 when any test fails.

## [0.5.42] - 2026-12-09

### Fixed
- Tasks were marked done without any code change. In dealerline-5 three tasks titled "replace the stub handlers" passed a `cargo check` verify and committed only `.forge` files, and the three 501 stubs stayed. Two new checks run after the verify passes:
  - A task whose title or description talks about stubs, 501 or NOT_IMPLEMENTED must leave fewer stub lines than it found. This works for every task, so a split cannot lose it.
  - A task that changed no file outside `.forge` gets one more attempt with the message "NO CODE CHANGED". A second pass with no change is accepted and logged as `noop_accepted`, because the work may already be done. Build-fix tasks and tasks whose title starts with verify, check, confirm, audit, review, run or validate are exempt.

### Changed
- `forge_ab.py`: a gate already red at the start commit no longer fails the task, and `--label` keeps the results of other models apart.

## [0.5.41] - 2026-12-08

### Fixed
- The worker crashed on Rust trait errors. In 0.5.38 the regex for 501 stub handlers took the name `NOT_IMPL_RX`, and that name already held the regex for "X is not a Trait" errors. `investigate()` then read a group that did not exist and raised `IndexError`. The stub regex is now `HTTP501_RX`. A new test fails when any module-level name is defined twice.

### Added
- `forge_ab.py`: an A/B bench for worker settings. It replays real tasks from the commit where each one started, in a fresh worktree, and reports pass rate, wall time, LLM time and tokens per setting. Results are saved per pair, so a stopped bench resumes.
- Worker knobs for the bench, all off by default: `FORGE_EDIT` (an `edit_file` tool for small diffs), `FORGE_NOTHINK` (no thinking), `FORGE_STACK_VERIFY` (the stack build command as verify), `FORGE_TRIM` (smaller history between turns). The worker also counts LLM calls, seconds and tokens in `LLM_STATS`.

## [0.5.40] - 2026-12-08

### Fixed
- A split dropped the "no 501 stubs left" check. E4 split into "use the library crate" and "replace the stub handlers", and the second child lost `must_nostub`, so it could pass with the stubs still there. The last child of a split now keeps `must_nostub` with the other real-program checks.

## [0.5.39] - 2026-12-08

### Fixed
- A new entry-point fault waited behind an old one. `ensure_entry_point` did nothing while any entry task was pending, so the split-crate fault from 0.5.38 never got a task. It now skips only the fault kinds a pending task already covers, and adds a task for the new ones.

## [0.5.38] - 2026-12-08

### Added
- Two new entry-point faults. Tasks were finishing, but their code never reached the running program, so acceptance did not move.
  - **Split crate (Rust).** `src/main.rs` declared its own `mod server; mod db;` while `src/lib.rs` declared every module. The binary built a second copy of those two modules, and the modules only in `lib.rs` (inbox, conversation, intent, outbox) never ran. forge reports the duplicated and unreachable modules and the `use crate::{...}` line to write. The task passes only when `main.rs` uses the library (`must_lib`).
  - **Stub handlers.** When two or more acceptance tests get `501`, forge lists the product lines that still answer 501 Not Implemented (or `todo!()`, `NotImplementedError`). The task passes only when none is left (`must_nostub`).

## [0.5.37] - 2026-12-08

### Fixed
- After a harness change every task was rejected as an "acceptance regression" with an empty list of lost tests. The old score (4) came from the old harness, and the new harness measured 3 on the same code. The run then finished no task, and the supervisor would not extend.
  - forge stores a fingerprint of the harness and the test files with each score. When the fingerprint changes, the new score becomes the reference, and the change is logged as `acceptance_rebased`.
- A build-fix task stayed blocked after the build was green again, and it held the run. At run start, forge closes any open build-fix task when the gate passes (`build_fix_obsolete`).

## [0.5.36] - 2026-12-08

### Fixed
- A sleeping machine spent the time budget. The Mac slept 2.8 h and the supervisor counted it as work time, so the run almost ran out of budget.
  - Budgets, task caps and attempt timers use an awake clock: wall time minus sleep. `time.monotonic()` stops while the Mac sleeps.
  - The supervisor logs `machine_slept` on wake and moves `deadline_ts` by the slept time, so status and resume show the real time left.
  - The stall timer starts again at wake, so a quiet log during sleep does not kill the run.

## [0.5.35] - 2026-12-07

### Fixed
- Acceptance stayed at 4/79 while tasks finished. About 20 failures came from the test harness, and the product was fine.
  - `run_cli` now takes `data_dir=` and `env=`. `App.run_cmd` and `App.run_cli` call the CLI.
  - The harness parses a JSON body even when the server sends no JSON Content-Type.
  - `run_cli` drops cargo warnings and build steps from stderr, so text checks see only what the program printed.
- The quoter now reads every string literal with Python's tokenizer. It catches calls built from several literals and files with apostrophes in comments.
- The quote fix is committed at once. Before, a failed task rolled the tree back and lost it.

### Added
- The acceptance report has a "WHY THE TESTS FAIL" section: the error line of each failing test, grouped, most common first. A test that misuses the harness API is marked.

## [0.5.34] - 2026-12-07

### Fixed
- A program that fails when its data dir does not exist yet ("unable to open database file") is a measured entry-point fault. The fix task gets the db module and the entry point. It passes only when the same failing call works with a data dir that does not exist.
- A test that wrote `run_cli("x create --name Acme Motors")` had its value split by the shell, so the program rejected `Motors`. At run start, forge quotes such values in the acceptance tests, but only for words the CLI trace shows were rejected. Then it updates the test baseline.

## [0.5.33] - 2026-12-07

### Fixed
- About 45 acceptance tests failed inside forge's own harness before they reached the product. A test that overrides `setUpClass` or `setUp` without `super()` now still gets `self.app`: the app starts on first use and stops with its class. A test may now set `self.data_dir`, which was a read-only property.
- The rejected-option check tried one call per option, so `--data-dir` before the subcommand passed while it still failed after it. It now tries up to 4 real failing calls per option, with different shapes, from the acceptance CLI trace.

## [0.5.32] - 2026-12-07

### Fixed
- An entry-point fault the acceptance tests show (an option the CLI rejects, an unwired command, no server on $PORT) waited behind a stuck task, because the integration check only runs after a task finishes. Every run now checks this at start. When the build is green and the tests show such a fault, an `E` task to fix it goes first, before the stuck task.

## [0.5.31] - 2026-12-07

### Fixed
- All 79 acceptance tests failed because the CLI rejected `--data-dir`, and nothing saw it. The tests only checked the exit code, so the error text never reached forge. The harness now records what the program printed for every failing CLI call. Acceptance output ends with the most common errors and one example call for each.
- Options the program rejects (clap, argparse, cobra, commander) are a measured product fault, like an unwired command. The fix task gets the CLI parser files and what CONTRACT says about each option. It passes only when the program accepts each option in the same call a failing test made.
- The integration check found a cause in the product but planned no task, and the run went on unchanged. Now a cause with no task gets a fallback task built from the cause.
- The product probe filters out compiler warnings, so the Architect sees the real error message.

## [0.5.30] - 2026-12-07

### Added
- Time cap per task: 15% of the run, between 45 and 90 minutes. A task that uses it without passing goes to the split, whatever its diagnosis. Logged as `task_overtime`.
- The worker prompt fits the context window the server really loaded (LM Studio `/api/v0/models`, or `FORGE_CTX`). Old tool outputs are trimmed first. The task, the system prompt and every assistant step stay whole.
- An HTTP 400 from the model server trims the prompt harder and sends it again, instead of failing three times with the same prompt.

## [0.5.29] - 2026-12-07

### Added
- The supervisor extends a used budget by itself. It counts the top tasks left and the hours each finished top task took, adds 15%, and gives that much more time (1 to 12 hours). It only extends when the last budget finished a task or raised the acceptance score, and at most 3 times (`FORGE_MAX_EXTENSIONS`). Each extension is logged as a `budget_extended` event. `supervise --no-extend` turns it off, and the bench always uses it.

## [0.5.28] - 2026-12-07

### Fixed
- The worker ignored the in-memory database warning, so the server lost its data between requests and no acceptance test could pass. The project gate now fails while product code opens an in-memory database. The task gets the offending files and the db module, and must open the real database file.

## [0.5.27] - 2026-12-06

### Fixed
- A worker that needed a product file it did not own faked it with an in-memory database. Now a product file asked for twice is granted, and the refusal tells the worker to use what the file exports.
- Product code that opens an in-memory database gets a warning on write and shows up as a stub in the investigation. Test code and `#[cfg(test)]` blocks may still use one.

## [0.5.26] - 2026-12-06

### Fixed
- Database files (`*.db`, `*.sqlite`, their journal and WAL files) go into .gitignore, and a tracked one leaves the index. Before, a task committed the `dealerline.db` that a test run created.

## [0.5.25] - 2026-12-06

### Fixed
- Placeholder endpoints that answer 501 (NOT_IMPLEMENTED) stay in the investigation as information, but the cause-line guard no longer asks the worker to change them. They are later tasks' work, and the guard pulled the worker away from the real cause.

## [0.5.24] - 2026-12-06

### Fixed
- The cause-line guard checks the lines found before the worker's edit. Before, it checked the lines of the fresh investigation, which exist by definition, so it said "unchanged" after the worker had changed the line and sent it back for nothing.
- The run log shows when a write is refused (for example a file outside files_owned).

## [0.5.23] - 2026-12-06

### Added
- The worker prompt says what the real program must do (listen on $PORT, answer routes, know commands), and that a test alone cannot make the task pass.
- When the investigation finds the cause in product code, the prompt says to fix it there and never change a test to work around it. If the worker edits only tests in a turn, the next message sends it back to the product file. Before, a task titled "Create integration test" found the real bug in `main.rs` and then patched the test around it.

### Fixed
- The failure reason on the dashboard prefers real error lines (`error:`, `NOT SERVING`, a panic) over any line that contains "not found".

## [0.5.22] - 2026-12-06

### Added
- Runtime investigation for a failure with no compiler error, such as a test that fails because nothing answers. It starts the real program the way the tests do, and shows why it stops (for example `unable to open database file: ./dealerline.db/dealerline.db`), with the code around the line that prints that message. It also lists lines in product code that are still stubs (`Stub: in production this would be...`, `todo!()`, `NOT_IMPLEMENTED`). The cause-line guard uses those lines too.

## [0.5.21] - 2026-12-06

### Added
- The investigation also runs inside an attempt, after each failed verify. Before, it ran only between attempts, and the worker saw only the raw error during its turns.
- A guard on the cause line. The investigation names the line that makes the wrong type, for example `pub fn app(...) -> Router<AppState>`. If that line is still unchanged after the worker's edit, the next message tells the worker to change that line first. Before, the model got the right lead and kept editing the line where the error was reported.
- The run log shows what the worker writes in each turn, so a person can see whether it read the investigation.

## [0.5.20] - 2026-12-05

### Added
- An investigation step after each failed attempt. It does what a person does with a compiler error:
  1. Read the line the error points to in the project.
  2. Follow each call on that line to the function that builds the value, and show its signature. The cause is often there, far from the error.
  3. For "type X does not implement trait T", search the library source for the types that do implement T, and show them next to X.
  4. Show the library function's full signature and the first example from its doc comment.
- The worker, the split and the rewrite get this investigation. The worker must name the line that creates the wrong type before it edits. Files the investigation finds become editable for the task.
- The `investigated` event, and a line on the dashboard with the lead.

### Fixed
- `local-forge resume <project> --hours N` gives a finished run N more hours. Before, a run whose budget was used came back with 0.5 h.
- The dashboard says the run is over when the supervisor finished or stopped it.

## [0.5.19] - 2026-12-04

### Added
- Known fixes for errors a small model repeats. When a failure matches one (axum `Router<AppState>` passed to `axum::serve`, axum 0.8 `/:id` paths, axum handler signatures, a rusqlite Connection shared across threads), the retry prompt, the split and the rewrite get the exact change to make. Before, T1.3 in a Rust run failed three times on the same axum error.

## [0.5.18] - 2026-12-04

### Added
- The dashboard shows what the run is doing right now, in one plain line: the task, the attempt, the minutes on it, and whether it waits for the local model or runs the verify. It also shows why the last try failed and warns when a task takes more than 45 minutes or the log stops moving.
- Each `task_diagnosed` event carries `why`: the one failing line from the verify output.

### Fixed
- The walking skeleton T1 must serve on $PORT when the plan has a run command. Before, T1 passed with a stub server that never listened, and every later test failed on it.
- A split child that owns only test files may also edit its siblings' files. Before, a test child failed again and again on code it was not allowed to change.

## [0.5.17] - 2026-12-04

### Fixed
- A split puts the proof on a child that changes code. A child that only verifies or checks is folded into the child before it, and its check joins that child's verify. Before, the real-program proof (routes, wiring, a higher acceptance score) went to a last "verify" child that changed nothing and got blocked, while the children that edited code passed without proof.
- The split prompt says every child changes code, the last child completes the parent's goal, and what the real program must show for it to pass.

## [0.5.16] - 2026-12-04

### Fixed
- A route that answered once must keep answering. Forge saves each route the real server answered, and the project gate fails when one returns 404 or 405 again. On a Rust run, a later task dropped `/analytics` from the router and nothing noticed.

## [0.5.15] - 2026-12-04

### Fixed
- Forge runtime files stay out of the project's git: `supervisor.json`, `forge.lock`, the run logs and `events.jsonl`. Forge stops tracking them at run start. When they were tracked, a checkout during a run put back an old `supervisor.json`, and `local-forge ps` reported a live run as dead.

## [0.5.14] - 2026-12-04

### Fixed
- A task that says it adds a route ("POST /calls") passes only when the real server answers that route. Forge starts the server and calls each one. A 404 or 405 fails the task, and the task may then edit the router files. On a Rust run, 7 routes passed their tasks while the router only registered `/health` and `/analytics`, so every HTTP acceptance test got a 404.
- A run starts with a route audit. Routes that finished tasks claimed but the server does not answer become the first task.
- `async fn main` counts as an entry point.

## [0.5.13] - 2026-12-04

### Fixed
- A fix round waits for the plan. With 0 tests passing and most feature tasks still pending, the Architect planned the same features again as fix tasks. A stall now counts once a test has passed, or once half the planned tasks were worked on. A command the tests call that the program does not know still starts a round at once.
- A new fix round drops the pending tasks of earlier rounds. They were planned against code that changed since, and they piled up as duplicate work.

## [0.5.12] - 2026-12-03

### Fixed
- The acceptance harness accepts `run_cli` arguments as a list. It quotes each item. On a Rust run, 21 tests failed in the test code itself because they passed a list.
- Every test case has `self.data_dir`, the same per-test folder that `run_cli` uses. 13 tests read it and failed before they checked anything.

## [0.5.11] - 2026-12-03

### Fixed
- Forge finds the programs a project builds. `run_cmd` and `cli_cmd` call the program by name (`dealerline serve`), and Cargo puts it in `target/debug`, which was never on PATH. Every server check and every acceptance test failed with "command not found", whatever the code did. Forge, the harness and every verify now put `target/debug`, `target/release`, `bin`, `node_modules/.bin` and `.venv/bin` first on PATH.
- The server check passes `PORT`, `DATA_DIR` and `DB_PATH` in the environment. Set inline before `run_cmd`, they came after the shell expanded `$PORT`, so `--port $PORT` got an empty value.

## [0.5.10] - 2026-12-03

### Fixed
- A pipe into `tail` or `head` no longer hides a failed check. `cargo test x | tail -3` exited with tail's code, so a build error passed. Forge reads the whole output itself, so it drops those pipes from every verify.
- A `cargo test` verify that prints no `test result` line fails.
- Rust files that no `mod` declaration reaches fail the gate. Cargo skips them without a word. On a real run, 3 tasks passed while their files were never compiled. The failing task may now edit the parent file that declares the module, and the plan gives that file to any task that adds a source file.

## [0.5.9] - 2026-12-03

### Fixed
- A task's verify that runs 0 tests fails. `cargo test <name>`, `go test -run <name>` and `node --test` exit 0 when the filter matches nothing. On a Rust run, 4 tasks passed this way in 30 seconds each, with no code behind them.
- A verify can only check. The plan check refuses a verify that writes files: heredocs, `cat >`, `tee`, `touch`, `sed -i`, git writes, or a redirect into a source file.
- Every task starts from the last green commit. The rollback after a failed task now also clears staged edits and merge conflicts. Before, `git checkout` kept staged edits, so each task started on the broken tree of the task before it.
- Build output stays out of git. Forge writes the stack's ignores (`target/`, `node_modules/`, `.venv/`) and stops tracking files that were committed. A tracked `target/` made a `git stash pop` fail, and from then on every commit and rollback failed.
- A run starts on a green build. If the last commit does not build or its tests fail, the first task fixes the build, with the compiler output as evidence.
- A commit that fails clears the index and tries again, and the failure is logged.
- The Python gate compiles the project again. Its exclude pattern matched the `./` of every path, so it checked nothing.

### Changed
- Acceptance decides when a task is done. A task that breaks a black-box test that passed before is sent back, after one rerun to rule out a flaky test. The last task of a fix round or an integration check must raise the score.
- T1 of every plan is a walking skeleton: the entry point, the dispatcher with every command registered, the server on `$PORT` with `/health`, and one test.
- The supervisor skips the retry when the same tasks block on the same errors again, and goes to a re-plan. A re-plan needs half an hour left (it was one hour).

## [0.5.8] - 2026-12-03

### Fixed
- The acceptance suite can only grow or be corrected. Forge saves every test it writes. Before each acceptance run, a file that lost a test or an assertion is put back, and a test file that forge did not write is removed. A QA correction that drops a test or an assertion is refused. On a real Rust run, a correction cut 8 tests down to 2 `--help` checks, and the run was marked accepted.
- QA covers every feature in the idea. It first lists the feature areas (up to 8), then writes one test file per area. QA now reads the whole idea. Before, it wrote one file in one answer, and long ideas were cut at 4,000 characters. On the same run, all 8 tests were about dealership setup, out of 15 features.

## [0.5.7] - 2026-12-03

### Fixed
- An empty fix plan no longer ends the run. Forge asks the Architect up to 3 times. If it still gets nothing, it builds one fix task per failing acceptance file, and each task's check is that file. A real run stopped with 5 hours left after two empty answers.
- Workers can never write under `acceptance/`. Before, this was only a planner rule.
- The dashboard shows why a run finished. "acceptance failed" or "blocked" appears in red. Before, every finished run showed "done".

## [0.5.6] - 2026-12-02

### Fixed
- Evidence from the real program now lives in its own field on the task. The worker sees it on every attempt, marked as more reliable than the description. Before, the rewrite step replaced the description and dropped the evidence, and on a real Go run it sent the worker back to the copy of the file that never runs.
- A split or re-plan keeps what the parent task had to prove. Every child gets the evidence and the files it names, and the last child must pass the same wiring or port check.

## [0.5.5] - 2026-12-02

### Fixed
- A wiring or port fix task may now edit the files the evidence names. Before, the task kept the files the planner listed, so the worker was not allowed to touch the file that really runs, and it failed 3 times in a row.

## [0.5.4] - 2026-12-02

### Fixed
- The port evidence now points at the code. When the server listens on the wrong port, forge lists every line that holds that port number, the files that exist twice, and the entry point. On a real Go run the worker kept fixing the port in a copy of the file that `main` never reaches.
- A task that fails the wiring or port check gets fresh evidence on every attempt, built from the code as it is now.

## [0.5.3] - 2026-12-02

### Fixed
- A server that ignores `$PORT`. The acceptance harness now sees when the app listens on another port and fails at once with the port it found. Before, each test class waited 180 seconds. A real Go run read `PORT` and then listened on 8080.
- Forge checks the server the way the tests start it. The probe, the fix plan and the integration check get "listens on port 8080 while $PORT=…" as evidence, and the fix task passes only when the real server answers on `$PORT`. From then on, the gate keeps it that way.

## [0.5.2] - 2026-12-02

### Fixed
- After a resume, new fix and integration tasks could reuse an ID that already existed (two `F1-T1`). New tasks now get a free ID, and their dependencies follow the rename.

## [0.5.1] - 2026-12-02

### Fixed
- Commands that exist in the code but never run. When the program says a command is unknown, forge searches the code for it. If the code defines it, forge shows the Architect where it is defined and where `main` really goes. It also flags a second command dispatcher and files that exist twice. A real Go run built `serve` in a dispatcher that `main` never called, and every fix landed in that same dead file.
- A task that wires a command now has to prove it. After its check passes, forge runs the real program with that command. The task fails if the program still says the command is unknown. Building the code is not enough.
- Once a command is wired, every later task keeps it wired. The project gate runs the program with it after each task.
- This check runs as soon as the acceptance output shows such a command. Forge no longer waits for 4 tasks with no gain.
- A resume after a failed finish gives acceptance its fix rounds and integration checks back.

## [0.5.0] - 2026-12-02

### Added
- Integration check. When 4 tasks in a row pass their own tests but the acceptance score does not move, forge stops and looks for the cause. It runs the real product the way the tests do and shows the Architect what the product says. The Architect then plans fix tasks that run before the rest, asks QA to correct the tests, or decides the pending tasks will fix it. Up to 3 checks per run.

### Fixed
- A check like `go test ./...; rm -rf "$DIR"` exited with the code of `rm`, so it passed even when the tests failed. Forge now keeps the check's exit code through trailing cleanup and drops a trailing `|| true`. This applies to every task check and to the smoke command.
- The supervisor keeps granting acceptance fix sets while they raise the acceptance score. It stops after a set with no gain.
- Short Architect calls (diagnosis, lessons, run_cmd) get a larger token budget, so reasoning models do not return an empty answer.

## [0.4.1] - 2026-12-02

### Fixed
- `run_cli` drops the program name when a test repeats it (`run_cli("app add x")`). Before, the CLI got the name twice and every CLI test failed.
- `run_cli` keeps one data directory per test. A test that runs `add` and then `list` now sees its own data, and tests stay isolated from each other.
- A plan with HTTP routes but no `run_cmd` gets one from the Architect. QA can no longer write HTTP tests for a product with no `run_cmd`.
- The acceptance harness is reinstalled on every run, so existing projects get harness fixes.

Found on a real Go run that scored 0 of 56 acceptance tests while the product partly worked.

## [0.4.0] - 2026-12-02

### Added
- Diagnosis from evidence. When the same error comes back after the code changed, forge runs the check again with the code removed. If the error is still the same, the code is not the cause, and forge repairs the check instead of splitting the task.
- Errors that match no known pattern go to the Architect, which says if the code, the check command or a dependency is at fault. Before, they were all treated as logic errors.
- Re-planning. When blocked work runs out of retries and at least an hour is left, the Architect plans a new approach for it (up to 3 times). Before, the supervisor stopped.
- Rules for the Architect. When a check command was wrong and its repair worked, forge saves a general rule and shows it in every later plan, split, rewrite and repair.
- Resumed projects retry their blocked tasks on the first run.

## [0.3.2] - 2026-12-02

### Fixed
- Commands drop any `cd` to an absolute path outside the project. Models often write `cd /root/<name> &&` from training data. On a real 24h Go run, this made every verify fail whatever the code did, caused 9 needless splits and stopped the run after 3 hours.
- `cd: ... No such file or directory` is diagnosed as a broken verify, so the Architect repairs the command and the worker is not blamed.
- The supervisor keeps retrying blocked runs while they still finish tasks. It stops only after 2 blocked runs in a row with no progress.

## [0.3.1] - 2026-12-02

### Fixed
- The Python gate calls `python3` and falls back to `unittest` when pytest is not installed. Before, it failed on every machine without pytest or without a `python` binary. Found by CI.
- Supervisor tests use a fake LLM server, so CI runs green on machines with no LLM.

## [0.3.0] - 2026-12-02

### Added
- `local-forge setup`: one command installs the CLI, the `/forge` slash commands and the MCP server for OpenCode, T3 Code, Claude Code and Codex. `--dry-run` and `--remove` are supported.
- `install.sh` one-line installer.
- English dashboard, Linux memory stats, CI on macOS and Linux with Python 3.10 to 3.13.
- Contributor docs, issue and PR templates.

### Fixed
- The acceptance harness returns redirects as is and exposes response headers.
- Tests that never ran (the app did not start) count as failed in the acceptance score.
- QA tests that call an unknown harness method, start processes or set `PORT` are rejected and rewritten.

## [0.2.0] - 2026-12-01

### Added
- Plan review: an independent reviewer checks SPEC, CONTRACT and tasks against the idea.
- QA role: black-box acceptance tests in `acceptance/`, written before any code, run through `run_cmd` or `cli_cmd`.
- Proactive split for tasks rated 8/10 or harder.
- Lessons per stack, kept across runs in `~/.local-forge/lessons/`.
- `local-forge bench` to score pipeline changes on fixed ideas and stacks.
- One-prompt `start` with intake, doctor, supervisor, dashboard and `--here` for the current repo.
- Local MCP server with `forge_start`, `forge_status`, `forge_stop` and `forge_resume`.
- Failure diagnosis with a fix per failure class, and acceptance fix rounds.
- Stack registry (Go, Rust, Python, Node, Node TS, Java, generic) with project gates that find tests with the toolchain itself.
- Persistent tests per task, file ownership, early stop when verify passes.
- Telemetry dashboard with the task graph, timeline and pipeline signals.

### Fixed
- The project gate ran the project's own `npm test`, which could skip most tests. Gates now discover the full test suite.
- `.forge/` is excluded from rollbacks.
- Harness-owned variables (`PORT`, `DATA_DIR`, `DB_PATH`) are stripped from `run_cmd`.

## [0.1.0] - 2026-11-29

### Added
- First recursive divide-and-conquer engine: Architect plan, Ralph loop worker, `verify_cmd` per task, split on failure, lock file and resume.

[0.3.1]: https://github.com/MBerguer/forge/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/MBerguer/forge/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/MBerguer/forge/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/MBerguer/forge/releases/tag/v0.1.0
