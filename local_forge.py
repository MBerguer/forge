#!/usr/bin/env python3
"""
local-forge: Autonomous Recursive Divide-and-Conquer Coding Engine for Apple Silicon.

Designed for 15+ hour unattended local sessions on LM Studio (M3 Max 64 GB):
  - Contract-first Architect phase (SPEC.md + CONTRACT.md + topological DAG .forge/tasks.json)
  - Ralph Loop execution (fresh context ~2K-6K tokens per atomic node, zero context rot)
  - Deterministic verification gate per node (verify_cmd) + atomic git commit on PASS
  - Recursive Divide & Conquer on failure: clean git rollback + split into 2-3 simpler child nodes
  - Continuous long-running mode (--hours 15 --continuous) for iterative milestones & E2E polish
  - Full crash resumability (all state persisted in .forge/) + optional macOS caffeinate wrapper

Zero external dependencies (Python 3.11+ stdlib only).
"""

import argparse
import datetime
import fcntl
import hashlib
import json
import os
import pathlib
import re
import signal
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import forge_quality as fq  # noqa: E402  (acceptance harness, acceptance runner, lessons)

__version__ = "0.5.70"
DEFAULT_API = os.environ.get("FORGE_API_URL", "http://127.0.0.1:1234/v1")

# run exit codes, read by the supervisor in forge_auto.py
EXIT_DONE = 0         # everything accepted; in continuous mode the audit found nothing more to do
EXIT_BLOCKED = 2      # a node is blocked (or pending behind a blocked node)
EXIT_ACCEPT_FAIL = 3  # acceptance failed and the fix rounds ran out
EXIT_BUDGET = 4       # the time budget ran out with work left
EXIT_LOCKED = 5       # another run holds the project lock
DEFAULT_MODEL = os.environ.get("FORGE_MODEL", "qwen/qwen4-35b-a3b")
LMS_BIN = os.environ.get("LMS_BIN", str(pathlib.Path.home() / ".lmstudio/bin/lms"))

WORKER_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file relative to project root.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file relative to project root.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List project files (excluding .git and node_modules).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_bash",
            "description": "Run a shell command in the project root (tests, linters, checks).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


EDIT_TOOL = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": "Change part of an existing file: replace the exact text `old` with `new`. `old` must appear "
                       "exactly once in the file; include a few lines around the change to make it unique. "
                       "Use this for every change to a file that exists. Use write_file only for new files.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
            "required": ["path", "old", "new"],
        },
    },
}


def knob(name: str, default: str = "1") -> bool:
    """Worker tuning switches, measured with forge_ab.py. FORGE_<NAME>=0 turns one off."""
    return os.environ.get(f"FORGE_{name}", default) not in ("0", "", "false", "no")


def worker_tools() -> list:
    return WORKER_TOOLS + ([EDIT_TOOL] if knob("EDIT", "0") else [])


# Token and time totals of every LLM call in this process: forge_ab.py and the run summary read them.
LLM_STATS = {"calls": 0, "seconds": 0.0, "prompt": 0, "out": 0, "reasoning": 0}
# Decode speed of recent calls. A local model shares the machine: other busy programs can cut its speed by 5x.
SPEED = {"rates": [], "warned": 0.0}
SLOW_TOK_S = 15


def busy_programs(min_cpu: float = 30.0, limit: int = 5) -> list[str]:
    """Programs that use the most CPU now, without the model server itself."""
    try:
        out = subprocess.run(["ps", "-axo", "pcpu=,args="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and re.match(r"^[\d.]+$", parts[0]) and float(parts[0]) >= min_cpu:
            if not re.search(r"llama-server|LM Studio|lmstudio|ollama", parts[1]):
                rows.append((float(parts[0]), parts[1][:90]))
    return [f"{c:.0f}% {a}" for c, a in sorted(rows, reverse=True)[:limit]]


def note_speed(prompt: int, out: int, dt: float) -> str | None:
    """Track decode speed. Returns a report, at most once an hour, when the recent median falls under SLOW_TOK_S."""
    d = dt - prompt * 0.0006  # prompt processing time, measured at about 0.6 s per 1K tokens
    if out < 400 or d <= 2:
        return None
    SPEED["rates"] = (SPEED["rates"] + [out / d])[-8:]
    r = sorted(SPEED["rates"])
    med = r[len(r) // 2]
    if len(r) < 5 or med >= SLOW_TOK_S or time.time() - SPEED["warned"] < 3600:
        return None
    SPEED["warned"] = time.time()
    busy = busy_programs()
    SPEED["pending"] = {"tok_s": round(med, 1), "busy": busy}
    return (f"[forge] the model generates at {med:.0f} tok/s (normal is 40+). Programs using the CPU now:\n  "
            + ("\n  ".join(busy) or "none found: check memory and swap"))


# =========================
# STACKS: per-technology rules for the Architect, and the project gate
# =========================
def _has(*names):
    return lambda root: any((root / n).exists() for n in names)


def _test_dirs(root: pathlib.Path) -> bool:
    return (root / "tests").is_dir() or (root / "test").is_dir()


def _python_tests(root: pathlib.Path) -> bool:
    return (root / "tests").is_dir() or any(root.glob("test_*.py")) or any(root.glob("tests/test_*.py"))


# pytest when it is installed (exit 5 = no tests), else unittest from the standard library (exit 5 = no tests on 3.12+).
# Both skip acceptance/, which only the acceptance runner executes.
PY_GATE = (
    'if python3 -c "import pytest" 2>/dev/null; then python3 -m pytest -q --ignore=acceptance; r=$?; [ $r -eq 0 ] || [ $r -eq 5 ]; '
    'else ok=0; '
    'if [ -d tests ]; then PYTHONPATH=".${PYTHONPATH:+:$PYTHONPATH}" python3 -m unittest discover -s tests -t tests; r=$?; [ $r -eq 0 ] || [ $r -eq 5 ] || ok=1; fi; '
    'if ls test_*.py >/dev/null 2>&1; then python3 -m unittest discover -s . -p "test_*.py" -t .; r=$?; [ $r -eq 0 ] || [ $r -eq 5 ] || ok=1; fi; '
    '[ $ok -eq 0 ]; fi'
)


# Each stack: how to detect it, what the Architect must know about it, and the project gate.
# The gate discovers every test file with the toolchain itself and runs them one file at a time. It never calls a
# project script (npm test, make test): the worker writes those scripts, and a stale one hides the real suite.
# gate: (command, condition). A command runs only when its condition holds, so a gate never
# fails on a check the project has not set up yet. The first failing command fails the gate.
STACKS = {
    "node-ts": {
        "markers": ["tsconfig.json"],
        "keywords": r"\btypescript\b",
        "rules": "TypeScript project. Keep one source language: .ts files only. Never create a .js file next to a .ts file. "
                 "Run TypeScript with the project's own tooling (tsc or tsx). Servers export createServer() and call listen() only when run directly.",
        "verify_example": "npx tsc --noEmit && npx tsx tests/store.test.ts",
        "gate": [("npx tsc --noEmit", _has("tsconfig.json")), ("npx tsx --test --test-concurrency=1", _test_dirs)],
        "test_runner": r"npm (run )?test|npx (tsx|vitest|jest)\b|node --test",
        "toolchain": "node --version && npx --version",
    },
    "node": {
        "markers": ["package.json"],
        "keywords": r"\bnode(\.js)?\b",
        "rules": "Node.js with CommonJS (.js). Verify with `node --check <file>` and `node --test <file>`. Never mix .ts files with plain node. "
                 "Servers export createServer() and call listen() only when run directly (require.main === module).",
        "verify_example": "node --check src/store.js && node --test tests/store.test.js",
        "gate": [("node --test --test-concurrency=1", _test_dirs)],
        "test_runner": r"node --test|npm (run )?test|npx (vitest|jest)\b",
        "toolchain": "node --version",
    },
    "rust": {
        "markers": ["Cargo.toml"],
        "keywords": r"\brust\b",
        "rules": "Rust with Cargo. Verify with `cargo check` for compilation and `cargo test <name>` for behavior. "
                 "Return Result for fallible functions, and never call unwrap() or expect() outside tests. Add a crate only when the task names it.",
        "verify_example": "cargo check && cargo test store::",
        "gate": [("cargo check --all-targets --keep-going", _has("Cargo.toml")), ("cargo test", _has("Cargo.toml"))],
        "test_runner": r"cargo (test|nextest)",
        "toolchain": "cargo --version",
    },
    "go": {
        "markers": ["go.mod"],
        "keywords": r"\bgolang\b|\b(en|in|with|con|using|usando) go\b|\bgo (backend|api|server|service|cli|project|proyecto)\b",
        "rules": "Go modules. Each package is one directory. Verify with `go vet ./...` and `go test ./<pkg>/...`. "
                 "Exported identifiers start with an uppercase letter. Handle every error value, never discard one with _.",
        "verify_example": "go vet ./... && go test ./store/...",
        "gate": [("go vet ./...", _has("go.mod")), ("go test ./...", _has("go.mod"))],
        "test_runner": r"go test",
        "toolchain": "go version",
    },
    "python": {
        "markers": ["pyproject.toml", "requirements.txt", "setup.py"],
        "keywords": r"\bpython\b",
        "rules": "Python 3.10+. Write tests with unittest from the standard library, so they run with or without pytest. "
                 "Verify with `python3 -m compileall -q <file>` and `python3 -m unittest <test file>`. Always call python3, never python. "
                 "Modules have no import-time side effects. Start servers only under if __name__ == '__main__'.",
        "verify_example": "python3 -m compileall -q src/store.py && python3 -m unittest tests/test_store.py",
        "gate": [
            ("python3 -m compileall -q -x '/\\.[^/]|/acceptance/' .", _has("pyproject.toml", "requirements.txt", "setup.py")),
            (PY_GATE, _python_tests),
        ],
        "test_runner": r"pytest|-m unittest",
        "toolchain": "python3 --version",
    },
    "java": {
        "markers": ["pom.xml"],
        "keywords": r"\bjava\b",
        "rules": "Java with Maven. Verify with `mvn -q -DskipTests compile` and `mvn -q test -Dtest=<Class>`. "
                 "One public class per file, named after the file. Never swallow exceptions silently.",
        "verify_example": "mvn -q -DskipTests compile && mvn -q test -Dtest=StoreTest",
        "gate": [("mvn -q -DskipTests compile", _has("pom.xml")), ("mvn -q test", _has("pom.xml"))],
        "test_runner": r"mvn .*\btest\b|gradle.*\btest\b",
        "toolchain": "mvn --version",
    },
    "generic": {
        "markers": [],
        "keywords": None,
        "rules": "Use the standard toolchain of the language named in the idea. Every verify_cmd must call that toolchain's compile or test command. "
                 "Never use a verify_cmd that only echoes text or returns true.",
        "verify_example": "the language's own compile or test command",
        "gate": [],
        "test_runner": None,
        "toolchain": "true",
    },
}


# Applies to every stack. One-off inline checks vanish after the node; test files stay and form the regression suite.
TEST_RULE = (
    "Each task that adds behavior owns a test file (listed in its files_owned) and its verify_cmd runs that file "
    "with the stack's test runner. Never verify with inline one-liners (node -e, python -c) or with existence checks "
    "(grep, test -f, ls, cat). Tests stay in the repo, so later tasks cannot silently break earlier ones. "
    "Each test file is isolated: it creates its own temporary database, files, and ports, and cleans them up."
)


# Applies to every stack. The QA role writes black-box tests against these commands before any code exists.
SERVER_RULE = (
    "If the product is a server, run_cmd starts it in the foreground, listens on the port in $PORT, and keeps all its data "
    "under $DATA_DIR (database file at $DB_PATH when set). If the product is a CLI, cli_cmd runs it. Black-box acceptance "
    "tests use these commands, so CONTRACT.md documents every route, payload, and status code exactly. "
    "No task creates or edits files under acceptance/: a separate QA role owns that folder. "
    "A CLI has exactly one command dispatcher, reached from main, and every subcommand is registered there. "
    "A task that adds or wires a subcommand verifies it by running the real program with that subcommand."
)


def stack_path(root: pathlib.Path) -> pathlib.Path:
    return forge_dir(root) / "stack.json"


def detect_stack_id(root: pathlib.Path, idea_text: str = "") -> str:
    """Marker files win. Otherwise the first-named language in the idea wins. Otherwise generic."""
    for sid, s in STACKS.items():
        if any((root / m).exists() for m in s["markers"]):
            return sid
    best = None
    for sid, s in STACKS.items():
        if not s["keywords"]:
            continue
        m = re.search(s["keywords"], idea_text or "", re.IGNORECASE)
        if m and (best is None or m.start() < best[1]):
            best = (sid, m.start())
    return best[0] if best else "generic"


def resolve_stack(root: pathlib.Path, idea_text: str = "", override: str | None = None) -> dict:
    """Precedence: --stack flag, then the saved .forge/stack.json, then detection."""
    if override:
        sid = override
    elif stack_path(root).exists():
        sid = json.loads(stack_path(root).read_text(encoding="utf-8")).get("stack", "generic")
    else:
        sid = detect_stack_id(root, idea_text)
    if sid not in STACKS:
        raise SystemExit(f"[forge] unknown stack '{sid}'. Options: {', '.join(STACKS)}")
    return {"id": sid, **STACKS[sid]}


def save_stack(root: pathlib.Path, sid: str):
    stack_path(root).write_text(json.dumps({"stack": sid}, indent=2) + "\n", encoding="utf-8")


# Output that means a check did not really run, even when the exit code is 0.
# A test runner that skips everything, or a check that could not reach its target, must not count as a pass.
FAKE_PASS_PATTERNS = re.compile(
    r"(?i)server not reachable|\b[1-9]\d* skipped\b|\bskipped:|--- SKIP|\bno tests? (found|ran|collected)\b|"
    r"\b0 tests? (run|ran|executed)\b|\bstructure verified\b|\btodo\b test|\bpending\b test"
)


def find_fake_pass(output: str) -> str | None:
    m = FAKE_PASS_PATTERNS.search(output or "")
    return m.group(0) if m else None


def no_tests_ran(output: str, cmd: str = "") -> str | None:
    """A test command whose name filter matches nothing exits 0 in cargo, go and node. That proves nothing.
    Only for a task's own verify: the project gate may run before any test exists."""
    out = output or ""
    if re.search(r"\bcargo (?:test|nextest)\b", cmd or "") and "test result:" not in out and "PASS [" not in out:
        return "cargo test printed no test result, so no test ran"
    cargo = re.findall(r"test result: \w+\. (\d+) passed; (\d+) failed", out)
    if cargo and sum(int(a) + int(b) for a, b in cargo) == 0:
        return "cargo ran 0 tests: the test name filter matched no test"
    if re.search(r"\[no tests to run\]|no test files", out) and not re.search(
            r"^--- (PASS|FAIL)|^ok\s+\S+\s+(\(cached\)|[\d.]+s)\s*(coverage:.*)?$", out, re.M):
        return "go test ran 0 tests: the -run filter or package has no test"
    m = re.search(r"^# (?:tests|pass) 0\s*$", out, re.M)
    if m and not re.search(r"^# tests [1-9]", out, re.M):
        return "node --test ran 0 tests"
    return None


def gate_file(root: pathlib.Path) -> pathlib.Path:
    return forge_dir(root) / "gate.json"


def load_gate(root: pathlib.Path) -> dict:
    try:
        return json.loads(gate_file(root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


HARNESS_ENV = re.compile(r"(?:\bexport\s+)?\b(PORT|DATA_DIR|DB_PATH)=(?:'[^']*'|\"[^\"]*\"|\S+)\s*;?\s*")


def sanitize_cmd(cmd: str) -> str:
    """The harness owns PORT, DATA_DIR and DB_PATH. A run_cmd that pins them would point tests at the wrong app."""
    return HARNESS_ENV.sub("", cmd or "").strip()


FOREIGN_CD = re.compile(r"(^|&&|;|\|\|)\s*cd\s+(\"[^\"]*\"|'[^']*'|[^\s;&|]+)\s*(&&|;|$)")


CLEANUP_HEADS = {"rm", "echo", "printf", "true", ":", "cd", "exit", "kill", "pkill", "wait", "sleep"}


def _top_level_split(cmd: str, sep: str = ";") -> list[str]:
    """Split on `sep` outside quotes, $( ) and backticks."""
    parts, cur, q, depth, i = [], [], None, 0, 0
    while i < len(cmd):
        c = cmd[i]
        if q:
            if c == "\\" and q == '"' and i + 1 < len(cmd):
                cur.append(cmd[i:i + 2]); i += 2; continue
            if c == q:
                q = None
        elif c in "'\"`":
            q = c
        elif cmd.startswith("$(", i):
            depth += 1; cur.append("$("); i += 2; continue
        elif c == ")" and depth:
            depth -= 1
        elif c == sep and depth == 0:
            parts.append("".join(cur)); cur = []; i += 1; continue
        cur.append(c); i += 1
    parts.append("".join(cur))
    return parts


def keep_exit_code(cmd: str) -> str:
    """`go test ./...; rm -rf "$DIR"` exits with rm's code, so it passes whatever the tests did.
    Keep the check's exit code through trailing cleanup, and drop a trailing `|| true`."""
    c = (cmd or "").strip()
    if not re.search(r"&&\s*[{(][^{}()]*\bexit\s+[1-9][^{}()]*[})]\s*\|\|\s*(true|:)\s*$", c):
        c = re.sub(r"\s*\|\|\s*(true|:)\s*$", "", c)  # `grep -q FAILED && { exit 1; } || true` is a negative check: keep it
    parts = [x for x in _top_level_split(c) if x.strip()]
    if len(parts) < 2:
        return c
    tail = []
    while len(parts) > 1 and parts[-1].strip().split()[0] in CLEANUP_HEADS and not re.match(r"\s*exit\s+\$", parts[-1]):
        tail.insert(0, parts.pop())
    if not tail:
        return c
    return "; ".join(x.strip() for x in parts) + "; __forge_rc=$?; " + "; ".join(x.strip() for x in tail) + "; exit $__forge_rc"


def localize_cmd(cmd: str, root: pathlib.Path) -> str:
    """Commands run in the project root. Models often add `cd /root/<name> &&` or `cd /app;` from training data.
    That path does not exist here, so every check fails whatever the code does. Drop each cd to an absolute
    path outside the project and keep relative cd steps."""
    root_s = str(pathlib.Path(root).resolve())

    def fix(m):
        target = m.group(2).strip("'\"")
        if not target.startswith(("/", "~", "$HOME")):
            return m.group(0)
        try:
            inside = str(pathlib.Path(os.path.expanduser(target.replace("$HOME", "~"))).resolve()).startswith(root_s)
        except Exception:
            inside = False
        if inside:
            return m.group(0)
        return m.group(1) + (" " if m.group(1) and m.group(3) else "")

    out = cmd or ""
    for _ in range(5):
        new = FOREIGN_CD.sub(fix, out).strip()
        if new == out:
            break
        out = new
    out = re.sub(r"^\s*(&&|;|\|\|)\s*", "", out)
    return route_grep_file(loud_test_grep(keep_exit_code(echo_captured_tests(mktemp_tail_x(drop_output_trims(out or (cmd or "")))))), root)


CAPTURED_TEST = re.compile(r"""(\b([A-Za-z_]\w*)=("?)\$\(\s*(?:cargo (?:test|nextest)|go test|pytest|python3? -m pytest|npm test|node --test)\b[^()]*\)\3\s*;(?:\s*([A-Za-z_]\w*)=\$\?\s*;)?)""")


def echo_captured_tests(cmd: str) -> str:
    """`out="$(cargo test 2>&1)"; ... printf "$out"` only on failure hides the test result line on success, and the
    fake-pass check then rejects a real pass. Print the captured output right after it is captured."""
    def fix(m):
        rest = cmd[m.end():m.end() + 40]
        if re.match(r'\s*(printf\s+\S+\s+"?\$\{?%s\b|echo\s+"?\$\{?%s\b)' % (m.group(2), m.group(2)), rest):
            return m.group(0)
        return m.group(0) + " printf '%%s\\n' \"$%s\";" % m.group(2)
    return CAPTURED_TEST.sub(fix, cmd or "")


MKTEMP_SUFFIX = re.compile(r"(\bmktemp\s+(?:-\w+\s+)*['\"]?[^\s'\"]*?X{3,}(?!X))([.-][\w.-]*)(['\"]?)(?=[\s)])")


def mktemp_tail_x(cmd: str) -> str:
    """BSD mktemp (macOS) fills the X's only at the end of the template. `mktemp /tmp/x.XXXXXX.log` makes the
    literal file `x.XXXXXX.log` once, and every later run fails with 'File exists'. Drop the suffix."""
    return MKTEMP_SUFFIX.sub(lambda m: m.group(1) + m.group(3), cmd or "")


TEST_GREP_Q = re.compile(r"(\b(?:cargo (?:test|nextest)|go test|pytest|npm test|node --test)\b(?:>&|&>|[^|;&])*\|\s*grep\s+)-([A-Za-z]*)q([A-Za-z]*)\s")


def loud_test_grep(cmd: str) -> str:
    """`cargo test | grep -q 'test result'` hides the output the forge reads, so every pass looks fake, and it passes
    on `test result: FAILED`. Show the grep's lines and keep the test's exit code with pipefail."""
    if not TEST_GREP_Q.search(cmd or ""):
        return cmd
    out = TEST_GREP_Q.sub(lambda m: m.group(1) + (f"-{m.group(2)}{m.group(3)} " if m.group(2) + m.group(3) else ""), cmd)
    return out if "pipefail" in out else "set -o pipefail; " + out


ROUTE_GREP = re.compile(r"(\bgrep\s+-q\w*\s+(?:'[^']*route[^']*'|\"[^\"]*route[^\"]*\")\s+)([\w./\-]+)")


def route_grep_file(cmd: str, root: pathlib.Path) -> str:
    """A check that greps for a route in a file with no router fails whatever the code does. Grep the router file."""
    if not ROUTE_GREP.search(cmd or ""):
        return cmd
    rb = None

    def fix(m):
        nonlocal rb
        f = pathlib.Path(root) / m.group(2)
        if f.is_file() and ROUTER_MARK.search(f.read_text(encoding="utf-8", errors="ignore")):
            return m.group(0)
        rb = rb or router_block(pathlib.Path(root))
        return m.group(1) + rb[0] if rb and rb[0] != m.group(2) else m.group(0)
    return ROUTE_GREP.sub(fix, cmd)


OUTPUT_TRIM = re.compile(r"\s*\|\s*(?:tail|head)(?:\s+-[nc])?\s+[-+]?\d+\b")


def drop_output_trims(cmd: str) -> str:
    """`cargo test x | tail -3` exits with tail's code, so a failed build passes. Forge reads the whole output
    itself, so a pipe into tail or head only hides the check's exit code. Drop it."""
    return OUTPUT_TRIM.sub("", cmd or "")


def save_gate_fields(root: pathlib.Path, **fields):
    """gate.json holds the Architect's smoke_cmd, run_cmd and cli_cmd. Empty values never erase a saved one."""
    for k in ("run_cmd", "cli_cmd"):
        if fields.get(k):
            fields[k] = sanitize_cmd(fields[k])
    for k in ("smoke_cmd", "run_cmd", "cli_cmd"):
        if fields.get(k):
            fields[k] = localize_cmd(fields[k], root)
    data = load_gate(root)
    data.update({k: str(v).strip() for k, v in fields.items() if v and str(v).strip()})
    gate_file(root).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def save_smoke_cmd(root: pathlib.Path, cmd: str):
    """The Architect's smoke command is stored per project. It is optional and empty when no entry point applies."""
    save_gate_fields(root, smoke_cmd=cmd)


def load_smoke_cmd(root: pathlib.Path) -> str:
    p = gate_file(root)
    if not p.exists():
        return ""
    try:
        return str(json.loads(p.read_text(encoding="utf-8")).get("smoke_cmd", ""))
    except json.JSONDecodeError:
        return ""


GREP_Q_RX = re.compile(r"(!\s*)?\bgrep\s+(-[A-Za-z]*q[A-Za-z]*)\s+(?:-e\s+)?(?:'([^']+)'|\"([^\"]+)\")\s+([\w./-]+)")


def grep_misses(vc: str, root: pathlib.Path, limit: int = 3) -> str:
    """The verify passed its build but a `grep -q PATTERN FILE` found nothing. The output never says which one,
    so the worker cannot tell. Name each missing pattern and show the closest lines in that file."""
    out = []
    for m in GREP_Q_RX.finditer(vc or ""):
        neg, flags, pat, file = m.group(1), m.group(2), m.group(3) or m.group(4), m.group(5)
        f = root / file
        after, before = vc[m.end():], vc[:m.start()]
        negative = (re.match(r"\s*(?:&&|;\s*then)\s*\{?\s*(?:echo[^;&|]*[;&]+\s*)?(?:cat[^;&|]*[;&]+\s*)?exit\s+[1-9]", after)
                    or re.search(r"\bif\s+!?\s*$", before) and re.match(r"\s*;\s*then\s+[^;]*exit\s+[1-9]", after))
        output = file.startswith("/") or re.search(r"(?:>|\btee\s+(?:-a\s+)?)\s*" + re.escape(file) + r"\b", vc)
        if neg or negative or output or not f.is_file():  # a match that fails the check, or the verify's own log
            continue
        ext = "E" if "E" in flags else ""
        icase = "i" if "i" in flags else ""
        rc, _, _ = run_sh(f"grep -q{ext}{icase} -- {shlex.quote(pat)} {shlex.quote(file)}", root)
        if rc == 0:
            continue
        words = sorted(re.findall(r"[A-Za-z_]\w{3,}", pat), key=len, reverse=True)
        near = ""
        if words:
            _, near, _ = run_sh(f"grep -n -- {shlex.quote(words[0])} {shlex.quote(file)} | head -4", root)
        out.append(f"- verify needs `{pat}` in {file}, and it is not there."
                   + (f" Closest lines:\n{near.strip()}" if near.strip() else f" `{words[0] if words else pat}` does not appear in it."))
        if len(out) >= limit:
            break
    if not out:
        return ""
    return ("[forge] The build is fine. These text checks of verify_cmd fail. Write the code so each pattern matches "
            "exactly:\n" + "\n".join(out))


TEST_TIMEOUT_RX = re.compile(r"panicked at[^\n]*\n[^\n]*(?:timeout|timed out|did not return)|TimeoutError|timed out after|Timeout -", re.I)
TIMEOUT_NOTE = ("\n[forge] A test failed on a timeout. The local model runs on this machine and slows everything "
                "while it answers, so a test that waits 1-5 s fails at random. Raise that test's waits to at least "
                "10 s per request and 30 s in total, and give each test its own data dir. The product code may be fine.")
GATE_TEST_RX = re.compile(r"\btest\b|pytest|jest|vitest")


def run_gate(root: pathlib.Path, stack: dict, include_smoke: bool = False) -> tuple[bool, str]:
    """Project-wide check. Runs after every passing node (stack gate only) and once at acceptance (stack gate + smoke)."""
    commands = [(cmd, cond) for cmd, cond in stack["gate"]]
    smoke = localize_cmd(load_smoke_cmd(root), root) if include_smoke else ""
    if smoke:
        commands.append((smoke, lambda _root: True))
    for cmd, cond in commands:
        if not cond(root):
            continue
        rc, out, err = run_sh(cmd, root, timeout=600)
        combined = (out or "") + (err or "")
        if rc != 0 and GATE_TEST_RX.search(cmd):
            # A test that fails once and passes on the same code is flaky (a timeout under load, a port in use).
            # It must not start a build fix: the code is fine, and the fix task would chase a failure it cannot see.
            rc2, out2, err2 = run_sh(cmd, root, timeout=600)
            if rc2 == 0:
                log_event(root, "flaky_gate", {"cmd": cmd[:120], "first": combined[-300:]})
                print(f"[forge] `{cmd}` failed once and passed on a rerun: a flaky test, the gate counts it as passed", flush=True)
                rc, out, err = rc2, out2, err2
                combined = (out or "") + (err or "")
        if rc != 0:
            note = TIMEOUT_NOTE if GATE_TEST_RX.search(cmd) and TEST_TIMEOUT_RX.search(combined) else ""
            return False, f"$ {cmd}\n" + combined[-1500:] + note
        fake = find_fake_pass(combined)
        if fake:
            return False, f"$ {cmd}\nexit 0, but the output shows a check that did not really run: '{fake}'\n" + combined[-800:]
    fakes = fake_stores(root)
    if fakes:   # the program forgets everything on exit, so no create-then-read check can ever pass
        return False, ("IN-MEMORY STORE: product code keeps its data in an in-memory database, so the data is "
                       "lost between commands and requests. Open the real database file (DATA_DIR / DB_PATH) "
                       "through the project's db module at each of these lines:\n" +
                       "\n".join(f"{f}:{i}: {t}" for f, i, t in fakes[:8]))
    if stack.get("id") == "rust":
        orphans = rust_orphans(root)
        if orphans:
            return False, ("NOT COMPILED: these files are not part of the crate, so cargo never builds or tests them: "
                           f"{', '.join(orphans[:10])}. Declare each one with `mod <name>;` in its parent "
                           "(src/main.rs or src/lib.rs, or the folder's mod.rs), or delete it.")
    miss = check_wired(root, load_gate(root).get("wired", "").split())
    if not miss and load_gate(root).get("serves") == "yes":
        miss = check_serves(root)
    if miss:   # a command that was wired, or a server that listened on $PORT, broke again
        return False, miss
    routed = [r for r in load_gate(root).get("routed", "").split("|") if r]
    lost = unrouted(root, routed) if routed else None
    if lost:   # a route that answered before is gone: some edit dropped it from the router
        return False, route_report(lost, router_files(root)) + " These routes answered before this change."
    return True, ""


def build_cmd(root: pathlib.Path, stack: dict) -> str:
    return " && ".join(cmd for cmd, cond in stack["gate"] if cond(root))


ERROR_PATH = re.compile(r"(?:-->\s*|^|\s)((?:[\w.-]+/)*[\w.-]+\.(?:rs|go|py|js|ts|java))(?::\d+)", re.M)


def audit_routes(root: pathlib.Path, state: dict) -> dict | None:
    """Routes that finished tasks claimed must answer. When some do not, the first task registers them:
    every later feature would be built on handlers that never run."""
    tasks = state.get("tasks") or []
    if any(t.get("must_route") and t["status"] in ("pending", "in_progress") for t in tasks):
        return None
    claimed = []
    for t in tasks:
        if t["status"] == "done":
            claimed += [r for r in claimed_routes(t) if r not in claimed]
    if not claimed:
        return None
    miss = unrouted(root, claimed[:20])
    if miss is None:
        return None
    answered = [r for r in claimed[:20] if not any(m.startswith(r + " ->") for m in miss)]
    if answered:
        mark_routed(root, answered)
    if not miss:
        return None
    files = router_files(root)
    n = 1 + sum(1 for t in tasks if re.match(r"R\d+$", t["id"]))
    task = {"id": f"R{n}", "title": "Register the routes that finished tasks built but the router never reaches",
            "description": route_report(miss, files), "evidence": route_report(miss, files),
            "must_route": [m.split(" ->")[0] for m in miss], "depends_on": [], "files_owned": files,
            "verify_cmd": "true", "depth": 0, "status": "pending", "attempts": 0, "max_attempts": 3}
    at = next((i for i, t in enumerate(tasks) if t["status"] == "pending"), len(tasks))
    tasks.insert(at, task)
    save_tasks(root, state)
    log_event(root, "routes_unwired", {"id": task["id"], "routes": miss[:12]})
    print(f"[forge] routes built but not registered: {', '.join(miss)}. Added {task['id']}.", flush=True)
    return task


def gate_in_clean_tree(root: pathlib.Path, stack: dict) -> bool | None:
    """Run the stack gate on HEAD in a fresh worktree. True means the code is fine and the failure comes from this
    folder: leftover processes, local files, a busy port. A build fix cannot repair that, so none is created.
    dealerline-5 made three build fixes (B12-B14) for a health test that passes in a clean worktree."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="forge-clean-"))
    wt = tmp / "wt"
    rc, _, _ = run_sh(f"git worktree add -q --detach '{wt}' HEAD", root, timeout=120)
    if rc:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    try:
        env = f"CARGO_TARGET_DIR='{forge_dir(root) / 'clean-target'}' " if stack.get("id") == "rust" else ""
        for cmd, cond in stack["gate"]:
            if cond(wt):
                rc, _, _ = run_sh(env + cmd, wt, timeout=1800)
                if rc:
                    return False
        return True
    finally:
        run_sh(f"git worktree remove --force '{wt}'", root, timeout=120)
        shutil.rmtree(tmp, ignore_errors=True)


def ensure_green_build(root: pathlib.Path, stack: dict, state: dict) -> dict | None:
    """The last commit must build and pass its own tests. When it does not, the first task is to fix the build,
    with the compiler output as evidence: every other task would fail on the same error."""
    tasks = state.get("tasks") or []
    if not tasks:
        return None
    open_fix = [t for t in tasks if t.get("build_fix") and t["status"] in ("pending", "in_progress", "blocked")]
    ok, out = run_gate(root, stack)
    if ok and open_fix:  # the build is green again: a fix task still open would only block the run
        for t in open_fix:
            t["status"] = "done"
            log_event(root, "build_fix_obsolete", {"id": t["id"]})
        save_tasks(root, state)
        print(f"[forge] the build is green; closed {', '.join(t['id'] for t in open_fix)}", flush=True)
    if ok or not build_cmd(root, stack) or any(t["status"] in ("pending", "in_progress") for t in open_fix):
        return None
    if gate_in_clean_tree(root, stack):
        log_event(root, "gate_env_only", {"out": out[-300:]})
        print("[forge] the gate fails here but passes on the same commit in a clean worktree: the code is fine, "
              "no build fix", flush=True)
        for t in open_fix:
            t["status"] = "done"
            log_event(root, "build_fix_obsolete", {"id": t["id"]})
        save_tasks(root, state)
        return None
    named = [m.group(1) for m in ERROR_PATH.finditer(out)] + re.findall(r'File "(?:\./)?([^"]+)", line \d+', out)
    files = sorted({f.lstrip("./") for f in named if (root / f.lstrip("./")).is_file()})[:8]
    n = sum(1 for t in tasks if t.get("build_fix")) + 1
    fix = {"id": f"B{n}", "title": "Fix the build: the last commit does not compile or its tests fail",
           "description": "Make the project build and its tests pass again. Change only what the errors point to. "
                          "Keep every feature that exists.",
           "depends_on": [], "files_owned": files, "verify_cmd": build_cmd(root, stack), "depth": 0, "status": "pending",
           "attempts": 0, "max_attempts": 3, "build_fix": True, "evidence": out[-4000:]}
    at = next((i for i, t in enumerate(tasks) if t["status"] == "pending"), len(tasks))
    tasks[at:at] = unique_ids([fix], tasks)
    log_event(root, "build_broken", {"id": fix["id"], "files": files})
    append_progress(root, f"The last commit does not build. Added `{fix['id']}` to fix it first.")
    print(f"[forge] the last commit does not build; {fix['id']} fixes it first", flush=True)
    return fix


ENTRY_KEYS = ("must_flags", "must_wire", "must_serve", "must_mkdir", "must_lib", "must_nostub")


def ensure_entry_point(root: pathlib.Path, stack: dict, state: dict) -> dict | None:
    """At the start of every run: when the acceptance tests show the program rejects how they call it (unknown
    option, unwired command, no server), fixing that comes first. Otherwise it waits behind whatever task is
    stuck, and every test keeps failing on the same first line."""
    tasks = state.get("tasks") or []
    if not tasks or not fq.acceptance_files(root):
        return None
    # a pending entry task covers its own faults; a new kind of fault still gets its own task
    covered = {k for t in tasks if t["status"] in ("pending", "in_progress") for k in ENTRY_KEYS if t.get(k)}
    if covered >= set(ENTRY_KEYS):
        return None
    ar = fq.run_acceptance(root)
    fixed = fq.quote_split_values(root, forge_dir(root) / "cli_trace.jsonl")
    if fixed:
        log_event(root, "acceptance_quoted", {"calls": fixed})
        append_progress(root, f"Quoted {len(fixed)} multi-word values in acceptance CLI calls (the shell split them).")
        print(f"[forge:qa] quoted {len(fixed)} multi-word option values the shell split in acceptance tests", flush=True)
        # commit now: a failed task rolls the tree back to HEAD, and an uncommitted fix would be lost
        git_commit_all(root, f"forge(qa): quote {len(fixed)} multi-word option values in acceptance tests")
        ar = fq.run_acceptance(root)
    faults = product_faults(root, ar.get("out", ""), skip=covered)
    if not faults["title"]:
        return None
    n = sum(1 for t in tasks if t.get("entry_fix")) + 1
    fix = apply_faults({"id": f"E{n}", "title": faults["title"],
                        "description": "The acceptance tests call the program in a way it rejects, so they fail before "
                                       "they check anything. Fix only the entry point, as CONTRACT describes it.",
                        "depends_on": [], "files_owned": [], "verify_cmd": build_cmd(root, stack) or "true", "depth": 0,
                        "status": "pending", "attempts": 0, "max_attempts": 3, "entry_fix": True}, faults)
    at = next((i for i, t in enumerate(tasks) if t["status"] in ("pending", "in_progress")), len(tasks))
    tasks[at:at] = unique_ids([fix], tasks)
    log_event(root, "entry_point_broken", {"id": fix["id"], "title": faults["title"][:160], "passed": ar.get("passed", 0)})
    append_progress(root, f"The acceptance tests show: {faults['title']}. Added `{fix['id']}` to fix it first.")
    print(f"[forge] {faults['title']}; {fix['id']} fixes it first", flush=True)
    return fix


def rust_orphans(root: pathlib.Path) -> list[str]:
    """Rust files under src/ that no `mod` declaration reaches. Cargo skips them without a word."""
    src = root / "src"
    if not src.is_dir():
        return []
    files = [f for f in src.rglob("*.rs") if "target" not in f.parts]
    text = {f: f.read_text(encoding="utf-8", errors="ignore") for f in files}
    out = []
    for f in files:
        rel = f.relative_to(src)
        if rel.parts[0] == "bin" or str(rel) in ("main.rs", "lib.rs"):
            continue
        name = f.parent.name if f.name == "mod.rs" else f.stem
        decl = re.compile(rf"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+{re.escape(name)}\s*[;{{]|#\[path\s*=\s*\"[^\"]*{re.escape(f.name)}\"")
        if not any(decl.search(t) for g, t in text.items() if g != f):
            out.append(str(f.relative_to(root)))
    return sorted(out)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def forge_dir(root: pathlib.Path) -> pathlib.Path:
    d = root / ".forge"
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_event(root: pathlib.Path, event_type: str, data: dict):
    entry = {"ts": utc_now(), "event": event_type, **data}
    with (forge_dir(root) / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def append_progress(root: pathlib.Path, line: str):
    p = forge_dir(root) / "progress.md"
    if not p.exists():
        p.write_text("# Forge Progress Log\n\n", encoding="utf-8")
    with p.open("a", encoding="utf-8") as f:
        f.write(f"- `{utc_now()}` {line}\n")


def run_sh(cmd: str, cwd: pathlib.Path, timeout: int = 120):
    """Run a shell command in its own process group. On timeout, kill the whole group so
    servers started by a verify command do not keep ports bound for the next node."""
    proc = subprocess.Popen(cmd, shell=True, cwd=str(cwd), env=fq.bin_env(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
        return 124, out or "", f"{err or ''}\nTIMEOUT: command exceeded {timeout}s and was killed"


def ensure_git(root: pathlib.Path):
    if not (root / ".git").exists():
        run_sh("git init -q", root)
        gi = root / ".gitignore"
        if not gi.exists():
            gi.write_text(".DS_Store\nnode_modules/\n__pycache__/\n.forge/events.jsonl\n", encoding="utf-8")
        run_sh("git add .gitignore && git commit -q -m 'chore: initialize local-forge workspace'", root)


def git_commit_all(root: pathlib.Path, msg: str) -> bool:
    rc, out, _ = run_sh("git status --porcelain", root)
    if not out.strip():
        return False
    safe_msg = msg.replace('"', "'")
    for _ in range(2):
        run_sh("git add -A", root)
        rc, _, err = run_sh(f'git commit -q -m "{safe_msg}"', root)
        if rc == 0:
            return True
        # Unmerged index entries (a failed stash pop) block every commit. Clear the index and try once more.
        run_sh("git reset -q", root)
    log_event(root, "commit_failed", {"msg": msg[:120], "err": (err or "")[-300:]})
    print(f"[forge] git commit failed: {(err or '').strip()[-300:]}", flush=True)
    return False


# Ratchet: a failed task whose code is close to building hands that code to the task that replaces it.
CHECK_CMDS = {"rust": "cargo check --all-targets --keep-going --message-format=short", "node-ts": "npx --no-install tsc --noEmit --pretty false"}
COMPILE_ERR_RX = re.compile(r"^(?:\S+:\d+:\d+: )?error(?:\[E\d+\])?: (?!aborting|could not compile)|\berror TS\d+:", re.M)
CARRY_MAX_ERRORS = 8
CARRY_RETRIES = 2  # extra rounds for a task that keeps getting closer to building


def compile_errors(root: pathlib.Path, stack_id: str) -> tuple[int | None, str]:
    """Compile errors in the working tree, and the checker output. None when the stack has no separate compile step."""
    cmd = CHECK_CMDS.get(stack_id)
    if not cmd:
        return None, ""
    rc, out, err = run_sh(cmd, root, timeout=300)
    text = (out + "\n" + err).strip()
    if rc == 0:
        return 0, text
    return len(COMPILE_ERR_RX.findall(text)) or None, text


HEAVY_VERIFY_RX = re.compile(r"\bcargo (?:test|build|nextest)\b|\bgo test\b|\bmvn\b|\bgradle\b")


def verify_timeout(cmd: str) -> int:
    """A verify that builds and tests the whole crate can take minutes while the local model loads the machine.
    Killing it at 120 s reports a timeout the code did not cause."""
    return 360 if HEAVY_VERIFY_RX.search(cmd or "") else 120


def error_digest(text: str, limit: int = 12) -> str:
    """Each compile error with the location line under it. Cargo prints errors first and warnings after,
    so the tail of a long output often shows only warnings."""
    lines, out = (text or "").splitlines(), []
    for i, l in enumerate(lines):
        if COMPILE_ERR_RX.search(l):
            loc = next((x.strip() for x in lines[i + 1:i + 3] if x.strip().startswith("-->")), "")
            out.append(l.strip() + (f"  {loc}" if loc else ""))
            if len(out) >= limit:
                break
    return "\n".join(out)


def hidden_compile_errors(root: pathlib.Path, output: str, limit: int = 2500) -> str:
    """A verify that prints only "Compilation failed" hides the compiler. When its output names no compile error,
    run the stack's own check and return the error lines it prints."""
    if COMPILE_ERR_RX.search(output or ""):
        return ""
    try:
        n, text = compile_errors(root, resolve_stack(root)["id"])
    except Exception:
        return ""
    if not n:
        return ""
    lines = [l for l in text.splitlines() if COMPILE_ERR_RX.search(l)]
    return ("[forge] your verify hid the compiler output. The compiler reports:\n" + "\n".join(lines))[:limit]


def save_carry(root: pathlib.Path, task: dict, stack_id: str) -> dict | None:
    """Before a failed task is rolled back, keep its code as a patch when it is close to building: at most
    CARRY_MAX_ERRORS compile errors, and fewer than the code it started from. Each hand-over must be closer, so
    a chain of failed tasks cannot pass the same broken code around."""
    n, _ = compile_errors(root, stack_id)
    base = task.get("carry_errors")
    if n is None or n > CARRY_MAX_ERRORS or (base is not None and n >= base):
        return None
    if not source_changed(root):
        return None
    d = forge_dir(root) / "carry"
    d.mkdir(exist_ok=True)
    safe = re.sub(r"[^\w.-]", "_", task["id"])
    patch = d / f"{safe}.patch"
    run_sh("git add -A -- . ':(exclude).forge'", root)
    rc, _, _ = run_sh(f"git diff --cached --binary -- . ':(exclude).forge' > '{patch}'", root)
    _, names, _ = run_sh("git diff --cached --name-only -- . ':(exclude).forge'", root)
    run_sh("git reset -q -- . ':(exclude).forge'", root)
    if rc or not patch.exists() or not patch.stat().st_size:
        return None
    return {"patch": str(patch), "errors": n, "files": names.split()}


def apply_carry(root: pathlib.Path, task: dict, stack_id: str) -> str:
    """Put the carried code of a failed task into the clean tree. Returns the note for the worker, or ''."""
    carry = task.pop("carry_in", None)
    if not carry:
        return ""
    rc, _, err = run_sh(f"git apply --binary '{carry['patch']}'", root)
    if rc:
        log_event(root, "carry_dropped", {"id": task["id"], "why": err.strip()[:200]})
        return ""
    task["carry_errors"] = carry["errors"]
    task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(carry.get("files") or []))
    n, out = compile_errors(root, stack_id)
    log_event(root, "carry_applied", {"id": task["id"], "errors": n, "files": len(carry.get("files") or [])})
    print(f"[forge] {task['id']} starts from the code of the failed task before it ({n} compile error(s) left).", flush=True)
    head = (f"[forge] This task starts from the code of an earlier attempt. That code is already in the files: "
            f"keep it and build on it. ")
    if n:
        errs = "\n".join(l for l in out.splitlines() if COMPILE_ERR_RX.search(l))[:2500]
        return head + f"The build has {n} compile error(s) left. Fix these first:\n{errs}"
    return head + "It compiles. Make the verify pass."


STRAY_BIN_RX = re.compile(r"(?:^|[\s/])(?:target/(?:debug|release)|dist|build)/[\w.-]+")


def reap_strays(root: pathlib.Path, min_age_s: int = 600) -> list[int]:
    """Kill programs this project built and left running: a test that spawns its server and panics never kills
    it. dealerline-5 had 40 `dealerline serve` processes, some 6 days old. Only processes whose working dir is
    the project and whose program lives in its build output, older than min_age_s, so a live test keeps its own."""
    rc, out, _ = run_sh("lsof -nP -d cwd -Fpn 2>/dev/null", root, timeout=30)
    if rc not in (0, 1) or not out:
        return []
    base, pid, mine = str(root.resolve()), None, set()
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid and (line[1:] == base or line[1:].startswith(base + "/")):
            mine.add(pid)
    killed = []
    for pid in sorted(mine - {os.getpid(), os.getppid()}):
        _, info, _ = run_sh(f"ps -o etime=,command= -p {pid}", root)
        m = re.match(r"\s*(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)\s+(.*)", info or "")
        if not m or not STRAY_BIN_RX.search(m.group(5)) or "local_forge" in m.group(5):
            continue
        age = int(m.group(1) or 0) * 86400 + int(m.group(2) or 0) * 3600 + int(m.group(3)) * 60 + int(m.group(4))
        if age < min_age_s:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            killed.append(pid)
        except OSError:
            pass
    if killed:
        log_event(root, "strays_reaped", {"pids": killed[:20], "count": len(killed)})
        print(f"[forge] stopped {len(killed)} program(s) of this project left running by earlier tests", flush=True)
    return killed


def git_rollback_working_tree(root: pathlib.Path):
    """Put the tree back to HEAD after a failed node: staged and unstaged edits and untracked files, outside .forge."""
    # Keep .forge out of the rollback: tasks.json and progress.md must survive a failed node.
    # reset first: checkout alone restores from the index, so staged edits and conflicts would survive.
    run_sh("git reset -q -- . ':(exclude).forge'", root)
    run_sh("git checkout -- . ':(exclude).forge'", root)
    run_sh("git clean -fd -e .forge", root)


def tree_dirty(root: pathlib.Path) -> bool:
    _, out, _ = run_sh("git status --porcelain -- . ':(exclude).forge'", root)
    return bool(out.strip())


BUILD_OUTPUT = {"rust": ["target/"], "node": ["node_modules/", "dist/"], "node-ts": ["node_modules/", "dist/"],
                "python": ["__pycache__/", ".venv/", ".pytest_cache/", "*.pyc"], "go": [], "java": ["target/", "build/"]}


FORGE_RUNTIME = [".forge/events.jsonl", ".forge/supervisor.json", ".forge/forge.lock", ".forge/*.log", ".forge/*.tmp",
                 ".forge/carry/", ".forge/clean-target/"]


DATA_FILES = ["*.db", "*.db-journal", "*.db-wal", "*.db-shm", "*.sqlite", "*.sqlite3"]


def ensure_ignores(root: pathlib.Path, stack_id: str) -> list[str]:
    """Build output never goes into git. Tracked build files make every stash, rollback and commit fragile."""
    want = [".DS_Store", "node_modules/", "__pycache__/", *FORGE_RUNTIME, *DATA_FILES, *BUILD_OUTPUT.get(stack_id, [])]
    gi = root / ".gitignore"
    have = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    add = [w for w in dict.fromkeys(want) if w not in have]
    if add:
        gi.write_text("\n".join([*have, *add]).strip() + "\n", encoding="utf-8")
    untracked = []
    # Runtime state changes every second. Tracked, a checkout or stash by anyone puts back an old copy:
    # an old supervisor.json made `ps` report a live run as dead.
    # A database the program or a test created is data. Tracked, every run and every rollback fights over it.
    for pat in [*FORGE_RUNTIME, *DATA_FILES]:
        _, out, _ = run_sh(f"git ls-files -- '{pat}'", root)
        for f in out.split():
            run_sh(f"git rm -q --cached -- '{f}'", root)
            untracked.append(f)
    for d in BUILD_OUTPUT.get(stack_id, []):
        if d.endswith("/"):
            _, out, _ = run_sh(f"git ls-files -- '{d}' | head -1", root)
            if out.strip():
                run_sh(f"git rm -r -q --cached -- '{d}'", root)
                untracked.append(d)
    if add or untracked:
        run_sh("git add .gitignore", root)
        run_sh("git commit -q -m 'chore: keep build output and forge runtime files out of git'", root)
    return untracked


def safe_path(root: pathlib.Path, rel: str) -> pathlib.Path:
    p = (root / rel).resolve()
    if not str(p).startswith(str(root.resolve())):
        raise ValueError(f"Path escapes project root: {rel}")
    return p


def list_project_files(root: pathlib.Path, limit: int = 120) -> list[str]:
    files = []
    skip = {".git", "node_modules", "__pycache__", ".venv", "dist", "build"}
    for p in sorted(root.rglob("*")):
        if any(part in skip for part in p.parts):
            continue
        if p.is_file():
            files.append(str(p.relative_to(root)))
            if len(files) >= limit:
                break
    return files


WANTED: dict[int, set[str]] = {}
FAKE_STORE_RX = re.compile(r"open_in_memory\(|[\"']:memory:[\"']|sqlite::memory:|sqlite:///:memory:")


def fake_store_lines(rel: str, text: str) -> list[int]:
    """Lines where product code keeps its data in memory. Test code may, the product must use the real file."""
    if TEST_PATH.search(rel):
        return []
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        if re.match(r"\s*#\[cfg\(test\)\]", line):
            break
        if FAKE_STORE_RX.search(line):
            hits.append(i)
    return hits


def fake_stores(root: pathlib.Path) -> list[tuple[str, int, str]]:
    hits = []
    for f, rel in _source_files(root):
        text = f.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        hits += [(str(rel), i, lines[i - 1].strip()) for i in fake_store_lines(str(rel), text)]
    return hits


def store_files(root: pathlib.Path) -> list[str]:
    """The fake-store files plus the db module they should call."""
    files = {f for f, _, _ in fake_stores(root)}
    files |= {str(rel) for _, rel in _source_files(root)
              if re.search(r"(^|/)(db|database|store|storage|repo)\.\w+$|(^|/)(db|database)/", str(rel))}
    return sorted(files)


def fake_store_warning(rel: str, text: str) -> str:
    hits = fake_store_lines(rel, text)
    if not hits:
        return ""
    return (f"\nWARNING: {rel} line {', '.join(map(str, hits[:5]))} opens an in-memory database in product code. "
            "Data is lost when the program exits, so every later command sees an empty store. "
            "Open the real database file (DATA_DIR / DB_PATH) through the project's db module.")


def owner_check(root: pathlib.Path, p: pathlib.Path, rel: str, allowed: set[str] | None) -> str:
    """The error for a write outside the task's files, or "" when the write may go ahead."""
    if rel.startswith("acceptance/"):
        return "ERROR: acceptance/ belongs to the QA role. Fix the product so the tests pass."
    if allowed and rel not in allowed:
        # Ownership keeps workers from editing other tasks' code or tests to make their own check pass.
        # A product file the worker asks for twice is real need: the gate still guards what it already does.
        if p.exists() and not TEST_PATH.search(rel) and rel in WANTED.setdefault(id(allowed), set()):
            allowed.add(rel)
        else:
            WANTED.setdefault(id(allowed), set()).add(rel)
            return (f"ERROR: {rel} is outside this task's files_owned ({', '.join(sorted(allowed))}). "
                    "Do not fake what that file should give you (no in-memory database, no copied code). "
                    "Read it and use what it exports. If the fix really belongs in that file, "
                    "write it again with the same path and forge will give it to you.")
    return ""


def exec_tool(root: pathlib.Path, name: str, args: dict, allowed: set[str] | None = None) -> str:
    try:
        if name == "edit_file":
            p = safe_path(root, args["path"])
            rel = str(p.relative_to(root.resolve()))
            if not p.exists():
                return f"ERROR: {rel} does not exist. Use write_file to create it."
            text = p.read_text(encoding="utf-8", errors="ignore")
            old, new = args.get("old", ""), args.get("new", "")
            n = text.count(old) if old else 0
            if n != 1:
                return (f"ERROR: `old` appears {n} times in {rel}; it must appear exactly once. "
                        + ("Read the file and copy the text exactly, with its indentation." if n == 0 else "Add lines around it."))
            refused = owner_check(root, p, rel, allowed)
            if refused:
                return refused
            content = text.replace(old, new, 1)
            p.write_text(content, encoding="utf-8")
            return f"Wrote {args['path']} (edited {len(old)} -> {len(new)} chars)" + fake_store_warning(rel, content)
        if name == "write_file":
            p = safe_path(root, args["path"])
            rel = str(p.relative_to(root.resolve()))
            refused = owner_check(root, p, rel, allowed)
            if refused:
                return refused
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args["content"], encoding="utf-8")
            return f"Wrote {args['path']} ({len(args['content'])} bytes)" + fake_store_warning(rel, args["content"])
        if name == "read_file":
            p = safe_path(root, args["path"])
            if not p.exists():
                return f"ERROR: File not found: {args['path']}"
            text = p.read_text(encoding="utf-8", errors="ignore")
            return text[:12000] if len(text) > 12000 else text
        if name == "list_files":
            return "\n".join(list_project_files(root)) or "(empty project)"
        if name == "run_bash":
            rc, out, err = run_sh(args["command"], root, timeout=90)
            combined = (out + "\n" + err).strip()
            return f"EXIT={rc}\n{combined[:8000]}"
        return f"ERROR: Unknown tool {name}"
    except Exception as e:
        return f"ERROR: {e}"


def extract_json_block(text: str):
    """Extract JSON object/array from raw model output (handles ```json fences or raw JSON)."""
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    candidates = [m.group(1).strip()] if m else []
    candidates.append(text.strip())
    for c in candidates:
        try:
            return json.loads(c, strict=False)
        except Exception:
            pass
    # Fallback: find first { ... } or [ ... ]
    for open_ch, close_ch in [("{", "}"), ("[", "]")]:
        i = text.find(open_ch)
        j = text.rfind(close_ch)
        if i != -1 and j != -1 and j > i:
            try:
                return json.loads(text[i : j + 1], strict=False)
            except Exception:
                pass
    raise ValueError(f"Could not parse JSON from model response: {text[:300]!r}")


def model_sampling_defaults(model: str) -> dict:
    ml = model.lower()
    if "inkling" in ml:
        return {"temperature": 1.0, "top_p": 1.0, "top_k": 0, "min_p": 0.0}
    if "flint" in ml:
        return {"temperature": 1.0, "top_p": 0.95, "top_k": 20}
    # Default: official Qwen3.8 coding parameters
    return {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "presence_penalty": 0.0}


def llm_headers(api_url: str) -> dict:
    """FORGE_API_KEY applies to every endpoint; FORGE_ARCHITECT_API_KEY only to FORGE_ARCHITECT_API_URL."""
    headers = {"Content-Type": "application/json"}
    key = os.environ.get("FORGE_API_KEY", "")
    arch_url = os.environ.get("FORGE_ARCHITECT_API_URL", "")
    if arch_url and api_url.rstrip("/") == arch_url.rstrip("/"):
        key = os.environ.get("FORGE_ARCHITECT_API_KEY", key)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


_CTX: dict[str, int] = {}


def loaded_context(api_url: str, model: str) -> int:
    """The context window the server really loaded for this model. LM Studio tells; others fall back to FORGE_CTX."""
    key = f"{api_url}|{model}"
    if key not in _CTX:
        n = int(os.environ.get("FORGE_CTX", "0") or 0)
        if not n:
            try:
                base = api_url.rstrip("/").rsplit("/v1", 1)[0]
                with urllib.request.urlopen(f"{base}/api/v0/models", timeout=5) as r:
                    for m in json.loads(r.read()).get("data", []):
                        if m.get("id") == model and m.get("loaded_context_length"):
                            n = int(m["loaded_context_length"])
            except Exception:
                pass
        _CTX[key] = n or 32768
    return _CTX[key]


def est_tokens(messages: list) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) // 3


def compact_messages(messages: list, keep_last: int = 4, keep_chars: int = 400) -> int:
    """Shrink old tool outputs in place: the newest stay whole, older ones keep their head. Returns chars removed.
    The task, the system prompt and every assistant step stay, so the worker still knows what it did."""
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    cut = 0
    for i in tool_idx[:-keep_last] if keep_last else tool_idx:
        c = messages[i].get("content") or ""
        if isinstance(c, str) and len(c) > keep_chars + 80:
            messages[i]["content"] = c[:keep_chars] + f"\n[... {len(c) - keep_chars} chars of old output trimmed to fit the context ...]"
            cut += len(c) - keep_chars
    return cut


def trim_history(messages: list) -> None:
    """Before each turn: file bodies the worker already wrote and old tool output leave the context. The file is
    on disk and the worker can read it again; resending it every turn costs prefill time and pushes the task out."""
    asst = [i for i, m in enumerate(messages) if m.get("role") == "assistant"]
    for i in asst[:-1]:
        for tc in messages[i].get("tool_calls") or []:
            fn = tc.get("function") or {}
            if fn.get("name") not in ("write_file", "edit_file"):
                continue
            try:
                a = json.loads(fn.get("arguments") or "{}") if isinstance(fn.get("arguments"), str) else dict(fn.get("arguments") or {})
            except ValueError:
                continue
            for k in ("content", "old", "new"):
                if isinstance(a.get(k), str) and len(a[k]) > 300:
                    a[k] = a[k][:120] + f"\n[... {len(a[k]) - 120} chars, already in the file on disk ...]"
            fn["arguments"] = json.dumps(a)
    compact_messages(messages, keep_last=2, keep_chars=600)


def fit_context(messages: list, ctx: int, max_tokens: int) -> str:
    """Compact old tool outputs until the prompt leaves room for the answer. Returns a note when it acted."""
    room = int(ctx * 0.9) - max_tokens
    if est_tokens(messages) <= room:
        return ""
    before = est_tokens(messages)
    for keep_last, keep_chars in ((4, 400), (2, 200), (1, 120), (0, 80)):
        compact_messages(messages, keep_last, keep_chars)
        if est_tokens(messages) <= room:
            break
    return f"context {before} -> {est_tokens(messages)} tokens (window {ctx})"


def call_llm(api_url: str, model: str, messages: list, tools: list | None = None, max_tokens: int = 8192, retries: int = 3):
    ctx = loaded_context(api_url, model)
    max_tokens = min(max_tokens, ctx // 3)
    note = fit_context(messages, ctx, max_tokens)
    if note:
        print(f"[forge] compacted old tool output: {note}", flush=True)
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": False,
        **model_sampling_defaults(model),
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                f"{api_url.rstrip('/')}/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers=llm_headers(api_url),
                method="POST",
            )
            t0 = time.perf_counter()
            with urllib.request.urlopen(req, timeout=900) as resp:
                data = json.loads(resp.read())
            dt = round(time.perf_counter() - t0, 2)
            u = data.get("usage") or {}
            LLM_STATS["calls"] += 1
            LLM_STATS["seconds"] += dt
            LLM_STATS["prompt"] += u.get("prompt_tokens", 0)
            LLM_STATS["out"] += u.get("completion_tokens", 0)
            LLM_STATS["reasoning"] += (u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
            slow = note_speed(u.get("prompt_tokens", 0), u.get("completion_tokens", 0), dt)
            if slow:
                print(slow, flush=True)
            ch = data["choices"][0]
            msg, fr = ch["message"], ch.get("finish_reason")
            if tools and not msg.get("tool_calls"):
                tcs = text_tool_calls(msg.get("content") or "")
                if tcs:  # the server did not parse the model's tool-call format: do it here
                    msg["tool_calls"], fr = tcs, "tool_calls"
                    msg["content"] = TEXT_TC_RX.sub("", msg.get("content") or "").strip()
                    LLM_STATS["text_tool_calls"] = LLM_STATS.get("text_tool_calls", 0) + 1
            if (not tools and fr == "length" and not (msg.get("content") or "").strip()
                    and payload["max_tokens"] < ctx // 2):
                # all tokens went to thinking: give the answer room and ask again
                payload["max_tokens"] = min(payload["max_tokens"] * 2, ctx // 2)
                print(f"[forge] the model spent every token thinking, asking again with max_tokens={payload['max_tokens']}", flush=True)
                continue
            return msg, fr, data.get("usage") or {}, dt
        except Exception as e:
            last_err = e
            body = ""
            if isinstance(e, urllib.error.HTTPError):
                try:
                    body = e.read().decode("utf-8", "ignore")[:300]
                except Exception:
                    pass
            if isinstance(e, urllib.error.HTTPError) and e.code == 400:
                # Almost always a prompt over the loaded window: shrink it harder and send again.
                ctx = int(ctx * 0.75)
                note = fit_context(messages, ctx, max_tokens) or "nothing left to trim"
                payload["messages"] = messages
                print(f"[forge] HTTP 400 ({body[:120]}), compacted old tool output: {note}", flush=True)
            wait_s = min(30, 5 * attempt)
            print(f"[forge] LLM call error (attempt {attempt}/{retries}): {e} — retrying in {wait_s}s", flush=True)
            time.sleep(wait_s)
    raise RuntimeError(f"LLM call failed after {retries} retries: {last_err}")


TEXT_TC_RX = re.compile(r"<tool_call>(.*?)(?:</tool_call>|$)", re.S)
TEXT_FN_RX = re.compile(r"<function=([\w.\-]+)>(.*?)(?:</function>|$)", re.S)
TEXT_PARAM_RX = re.compile(r"<parameter=([\w.\-]+)>\n?(.*?)\n?</parameter>", re.S)


def text_tool_calls(content: str) -> list[dict]:
    """Tool calls the model wrote as text: Qwen XML (<function=name><parameter=k>v</parameter>) or
    JSON ({"name": ..., "arguments": {...}}) inside <tool_call> tags."""
    out = []
    for i, m in enumerate(TEXT_TC_RX.finditer(content or "")):
        body = m.group(1).strip()
        name, args = None, {}
        fm = TEXT_FN_RX.search(body)
        if fm:
            name = fm.group(1)
            args = {k: v for k, v in TEXT_PARAM_RX.findall(fm.group(2))}
        else:
            try:
                j = json.loads(body)
                name, args = j.get("name"), j.get("arguments") or j.get("parameters") or {}
                if isinstance(args, str):
                    args = json.loads(args)
            except Exception:
                continue
        if name:
            out.append({"id": f"text_call_{i}", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)}})
    return out


PROBE_TOOL = {"type": "function", "function": {"name": "write_file", "description": "Write a file.",
              "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                             "required": ["path", "content"]}}}


def model_uses_tools(api_url: str, model: str) -> bool | None:
    """One small call: does this model answer with a tool call when it must? True, False, or None when the
    server did not answer. A worker that only writes prose never edits a file (Strand-Rust-Coder: 0 tool calls
    in 10 turns of the bench)."""
    msgs = [{"role": "system", "content": "You edit files only by calling tools."},
            {"role": "user", "content": "Create hello.txt with the text hi. Use the write_file tool."}]
    for _ in range(2):  # one miss can be chance; two in a row is the model
        try:
            msg, _, _, _ = call_llm(api_url, model, msgs, tools=[PROBE_TOOL], max_tokens=512, retries=1)
        except Exception:
            return None
        if msg.get("tool_calls"):
            return True
    return False


def pick_worker(root: pathlib.Path, api_url: str, worker_model: str, fallback: str, fallback_url: str) -> tuple[str, str]:
    """Keep the worker model when it calls tools. Otherwise use the Architect model, which plans with them."""
    if worker_model == fallback or model_uses_tools(api_url, worker_model) is not False:
        return worker_model, api_url
    log_event(root, "worker_no_tools", {"model": worker_model, "now": fallback})
    print(f"[forge] {worker_model} does not call tools, so it cannot edit files. The worker is now {fallback}.", flush=True)
    append_progress(root, f"Worker `{worker_model}` made no tool call in the probe. Switched the worker to `{fallback}`.")
    return fallback, fallback_url


def load_tasks(root: pathlib.Path) -> dict:
    p = forge_dir(root) / "tasks.json"
    if not p.exists():
        return {"milestone": 1, "tasks": []}
    return json.loads(p.read_text(encoding="utf-8"))


def save_tasks(root: pathlib.Path, data: dict):
    p = forge_dir(root) / "tasks.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def next_ready_task(tasks: list[dict]) -> dict | None:
    done_ids = {t["id"] for t in tasks if t["status"] in ("done", "split")}
    for t in tasks:
        if t["status"] != "pending":
            continue
        deps = t.get("depends_on") or []
        if all(d in done_ids for d in deps):
            return t
    return None


BROKEN_VERIFY_PATTERNS = re.compile(
    r"cd: [^\n]*No such file or directory|can't cd to|ReferenceError|SyntaxError|Unexpected (token|identifier)|is not defined|Cannot find module|MODULE_NOT_FOUND"
)


def is_verify_broken(err: str) -> bool:
    """True when the verify command itself is broken (bad JS, bad require path), not the worker's code.
    Such nodes need a verify repair, not another worker attempt or a split."""
    return bool(BROKEN_VERIFY_PATTERNS.search(err or ""))


WRITING_VERIFY = re.compile(
    r"<<-?\s*['\"]?\w+|\bcat\s+>|\btee\s|\btouch\s|\bsed\s+-i|\bgit\s+(add|commit|checkout|reset|stash)\b|"
    r"(?<![0-9&<>-])>>?\s*(?!/dev/null)[\w./-]+\.(rs|go|py|js|ts|tsx|toml|json|mod|java|html|css|sql|md|yaml|yml)\b")


def writes_files(vc: str) -> str | None:
    m = WRITING_VERIFY.search(vc or "")
    return m.group(0) if m else None


WEAK_CHECK_HEADS = {"grep", "egrep", "test", "[", "ls", "cat", "wc", "echo", "true", "stat", "file", "head", "tail", ":"}


def is_weak_verify(vc: str) -> bool:
    """True when every step of the command only checks that files or text exist."""
    steps = [s.strip() for s in re.split(r"&&|\|\||;|\|", vc) if s.strip()]
    return bool(steps) and all(s.split()[0] in WEAK_CHECK_HEADS for s in steps)


# Ordered: the first matching class wins. Each class maps to a remedy in run_loop.
FAILURE_CLASSES = [
    ("fake_pass", re.compile(r"did not really run")),
    ("not_serving", re.compile(r"NOT SERVING:|did not listen on \$PORT")),
    ("not_compiled", re.compile(r"NOT COMPILED:")),
    ("not_routed", re.compile(r"NOT ROUTED:")),
    ("unwired", re.compile(r"NOT WIRED:|unknown (?:sub)?command|invalid choice: '|No such command", re.I)),
    ("timeout", re.compile(r"TIMEOUT: command exceeded")),
    ("gate", re.compile(r"PROJECT GATE FAILED")),
    ("missing_dependency", re.compile(
        r"Cannot find module '[^./][^']*'|ModuleNotFoundError: No module named|can't find crate|unresolved import `[a-z_]+`|"
        r"no required module provides package|cannot find package|command not found", re.I)),
    ("interface_mismatch", re.compile(
        r"is not a function|is not a constructor|has no attribute|is not exported|does not provide an export|"
        r"no method named|cannot find (function|value|struct|type)|undefined: \w|undefined method|has no exported member|"
        r"Property '\w+' does not exist", re.I)),
    ("verify_broken", BROKEN_VERIFY_PATTERNS),
]
FAILURE_HINTS = {
    "fake_pass": "The verify exited 0 but skipped its checks. The verify must be repaired to really run.",
    "timeout": "The verify hung, usually a server that never exits. The verify must start, check, and stop on its own.",
    "gate": "The task passed its own check but broke the project-wide check. Fix the regression shown, keep the task's behavior.",
    "missing_dependency": "A package, module, or tool is missing. Splitting does not help: add it to the manifest owned by this task, or use the standard library.",
    "interface_mismatch": "The code calls a name or shape that does not exist. Use the exact exports shown in the dependency code and CONTRACT.",
    "verify_broken": "The verify command itself is broken (syntax or bad path).",
    "logic": "The code runs but gives the wrong result. Split into smaller steps that isolate the wrong behavior.",
    "not_serving": "The server runs but the tests cannot reach it. It must read PORT from the environment and listen on "
                   "that port, with its data under DATA_DIR. Pass the PORT value to the listener and remove any fixed port. "
                   "Building is not proof: start the real server with a PORT and connect to it.",
    "unwired": "The program does not know a command that the code defines. The entry point never reaches that code, "
               "often because two dispatchers exist and main calls the other one. Register the command in the dispatcher "
               "that main really calls, and delete the unused dispatcher. Building is not proof: run the real program.",
    "not_routed": "The server does not answer a route this task adds. Register the handler in the router that main "
                  "really starts, with the method and path shown. A handler that no route reaches never runs.",
    "not_compiled": "Some source files are not part of the build, so nothing in them is compiled or tested. "
                    "Declare each module in its parent file. Building is not proof while a file is left out.",
    "stuck": "The same error came back after the code changed, so the code is not the cause. The verify command or "
             "the environment is wrong (bad path, wrong directory, wrong test name, missing setup). Fix the command.",
}
VERIFY_FAULTS = {"fake_pass", "timeout", "verify_broken", "stuck"}   # remedy: repair the verify_cmd
NO_SPLIT = {"missing_dependency", "interface_mismatch", "gate", "stuck", "unwired", "not_serving", "not_compiled", "not_routed"}  # remedy: rewrite, skip the split
LLM_KINDS = ("logic", "verify_broken", "missing_dependency", "interface_mismatch")


def match_failure(err: str) -> str | None:
    """The known error shapes. None means no pattern matched."""
    for name, rx in FAILURE_CLASSES:
        if rx.search(err or ""):
            return name
    return None


def diagnose_failure(err: str) -> str:
    return match_failure(err) or "logic"


def error_signature(err: str) -> str:
    """The error with the noise removed (numbers, temp paths, timings), so two runs of the same failure compare equal."""
    lines = (err or "").strip().splitlines()[-20:]
    text = "\n".join(lines)
    text = re.sub(r"/(?:private/)?(?:var|tmp)/\S+", "<tmp>", text)
    text = re.sub(r"0x[0-9a-fA-F]+|\d+(?:\.\d+)?", "#", text)
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()


def code_fingerprint(root: pathlib.Path) -> str:
    return hashlib.sha1(capture_attempt_diff(root, limit=10**7).encode("utf-8", "ignore")).hexdigest()


def evidence_kind(err: str, prev: tuple | None, cur: tuple) -> str | None:
    """Diagnosis from evidence. prev and cur are (error_signature, code_fingerprint) of two attempts in a row.
    The same error after the code changed means the code is not the cause."""
    known = match_failure(err)
    if known not in (None, "logic"):
        return known
    if prev and prev[0] == cur[0] and prev[1] != cur[1]:
        return "stuck"
    return known


def same_error_without_code(root: pathlib.Path, cmd: str, sig: str) -> bool:
    """Proof for 'stuck': run the check with the worker's changes stashed. The same error without the code
    means the code is not the cause. The changes are restored afterwards."""
    rc, out, _ = run_sh("git stash push -u -q -- . ':!.forge'", root)
    if rc != 0:
        return False
    try:
        _, vout, verr = run_sh(cmd, root, timeout=120)
        return error_signature((vout + "\n" + verr).strip()) == sig
    finally:
        # Drop whatever the check created on the clean tree, then bring the worker's changes back.
        run_sh("git checkout -q -- . 2>/dev/null; git clean -fdq -e .forge", root)
        prc, _, perr = run_sh("git stash pop -q", root)
        if prc != 0:  # clear the index and the tree the check left, then try again
            run_sh("git reset -q; git checkout -q -- . 2>/dev/null; git clean -fdq -e .forge", root)
            prc, _, perr = run_sh("git stash pop -q", root)
        if prc != 0:
            print(f"[forge] could not restore the worker's changes from git stash: {perr.strip()[:200]}", flush=True)


def classify_failure(api_url: str, model: str, task: dict, err: str) -> str:
    """For an error no pattern knows: the Architect says if the code, the command or a dependency is at fault."""
    sys_prompt = (
        "A coding task failed its check. Classify the cause of the error. Answer with one kind:\n"
        "- logic: the code runs but gives a wrong result\n"
        "- verify_broken: the check command itself is wrong (bad path, wrong directory, wrong test name, bad syntax)\n"
        "- missing_dependency: a package, module or tool is not installed\n"
        "- interface_mismatch: the code calls a name or shape that does not exist\n"
        'Output ONLY JSON: {"kind": "..."}'
    )
    user = f"Check command:\n{task.get('verify_cmd', '')}\n\nError:\n{(err or '')[-2000:]}\n\nReturn ONLY the JSON object."
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}], max_tokens=4096)
    kind = str(_parse_json_obj(msg.get("content") or "").get("kind", "")).strip()
    return kind if kind in LLM_KINDS else "logic"


ERROR_HINTS = [
    (re.compile(r"Service<IncomingStream|Router<\w+>: .*Service<", re.S),
     "axum::serve takes a Router with all state given. Build it with `.with_state(state)` and return `Router` "
     "(that is Router<()>), never Router<AppState>. Then call `axum::serve(listener, app).await`. Do not wrap the router in a closure."),
    (re.compile(r"Path segments must not start with `:`|Path segments must not start with \*"),
     "axum 0.8 writes path parameters as `/calls/{id}`. The old `/:id` form panics at startup."),
    (re.compile(r"the trait `Handler<_, _>` is not implemented|Handler<_, _>` is not satisfied"),
     "An axum handler must be `async fn`, return something that implements IntoResponse, take State first and the body "
     "extractor (Json, Form, String) last. Add `#[axum::debug_handler]` to see which argument is wrong."),
    (re.compile(r"cannot be (shared|sent) between threads safely.*(rusqlite|Connection|RefCell)", re.S),
     "rusqlite::Connection is not Sync. Keep it in `Arc<Mutex<Connection>>` in the state and lock it inside the handler."),
]


def error_hints(err: str) -> str:
    """Known fixes for errors a small model keeps repeating. Each hint names the exact change."""
    return "\n".join(f"KNOWN FIX: {h}" for rx, h in ERROR_HINTS if rx.search(err or ""))


# =========================
# INVESTIGATION: what a person does when the same error comes back
# =========================
# 1. Read where the error points in the project.  2. Follow each call on that line to the function that builds the
# value: the cause is often a signature far from the error.  3. For "X does not implement T", ask the library which
# types DO implement T and compare with X.  4. Read the library function's signature and its doc example.
SITE_RX = [re.compile(r"-->\s+([^\s:]+):(\d+):\d+"),                       # rust
           re.compile(r"^\s*([\w./\-]+\.(?:go|ts|tsx|js|mjs|py|rs)):(\d+)(?::\d+)?", re.M),  # go, ts, eslint
           re.compile(r'File "([^"]+)", line (\d+)')]                        # python
DEF_RX = r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|func|def|function)\s+{name}\b[^{{:]*"
TRAIT_RX = re.compile(r"the trait bound `(?:for<[^>]*>\s*)?([\w:]+)(<[^`]*?>)?: ([\w:]+)<([\w:]+)")
NOT_IMPL_RX = re.compile(r"`([\w:]+)(<[^`]*?>)?` (?:does not implement|is not an?) `?([\w:]+)")
KEYWORDS = {"if", "for", "while", "match", "return", "Some", "Ok", "Err", "await", "let", "fn", "new", "map_err",
            "unwrap", "expect", "format", "println", "print", "len", "range", "append", "make", "self", "super"}


def _dep_roots(root: pathlib.Path, err: str) -> list[pathlib.Path]:
    """Library sources the error names, plus where the stack keeps its dependencies."""
    roots = set()
    for m in re.finditer(r"(/[^\s:]*?/(?:registry/src/[^/]+/[^/]+|pkg/mod/[^@\s]+@[^/\s]+|site-packages/[^/\s]+|node_modules/(?:@[^/]+/)?[^/\s]+))", err):
        p = pathlib.Path(m.group(1))
        if p.is_dir():
            roots.add(p)
    return sorted(roots)[:4]


def _signature(path: pathlib.Path, line: int, before: int = 0, after: int = 6) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    lo, hi = max(0, line - 1 - before), min(len(lines), line - 1 + after)
    return "\n".join(f"{i + 1}: {lines[i]}" for i in range(lo, hi))


def _doc_example(path: pathlib.Path, line: int) -> str:
    """The first code example in the doc comment just above a library function."""
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[:line]
    except OSError:
        return ""
    doc = []
    for l in reversed(lines[:-1]):
        t = l.strip()
        if t.startswith(("///", "//", "#", "*", '"""')) or not t:
            doc.append(re.sub(r"^\s*(///|//|#|\*)\s?", "", l))
            if len(doc) > 120:
                break
        elif t.startswith("#["):
            continue
        else:
            break
    doc.reverse()
    text = "\n".join(doc)
    m = re.search(r"```[a-z]*\n(.*?)```", text, re.S)
    return "\n".join(x for x in (m.group(1) if m else "").splitlines() if not x.lstrip().startswith("# "))[:900]


# Short, known fixes for the Rust errors local models hit most in forge runs. Shown only when the error is present,
# so the prompt stays small. (pattern over the compiler output, fix, extra file the worker may need to own)
RUST_HINTS = [
    (r"E04(?:32|33)\b.*(?:unresolved import|undeclared crate|use of undeclared)[^\n]*`(\w+)`",
     "`{0}` is not found. If it is an external crate, add it under [dependencies] in Cargo.toml. "
     "If it is your module, add `pub mod {0};` in src/lib.rs and import it as `crate::{0}`.", "Cargo.toml"),
    (r"no method named `collect` found|MappedRows",
     "rusqlite: `query_map` returns a Result. Write `stmt.query_map(params, |r| ...)?.collect::<Result<Vec<_>, _>>()?`.", None),
    (r"E0277\b[^\n]*Mutex<[^\n]*Clone|the trait `Clone` is not implemented for `(?:std::sync::)?Mutex",
     "A Mutex cannot be cloned. Keep shared state as `Arc<Mutex<T>>` and derive Clone on the struct that holds the Arc.", None),
    (r"E0277\b[^\n]*(?:Send|Sync)\b[^\n]*(?:Connection|RefCell)",
     "rusqlite::Connection is not Sync. In axum state use `Arc<Mutex<Connection>>` and lock it inside each handler.", None),
    (r"doesn't implement `std::fmt::Display`|E0277\b[^\n]*Display",
     "This type has no Display. Print it with `{{:?}}`, or turn JSON into text with `serde_json::to_string(&v)?`.", None),
    (r"E0282\b|type annotations needed",
     "Rust cannot infer the type. Name it: `let v: Vec<Row> = ...collect()?;` or `.collect::<Vec<_>>()`.", None),
    (r"E0596\b|cannot borrow `?\w+`? as mutable",
     "The variable must be mutable: declare it `let mut name = ...`, or take `&mut` in the function signature.", None),
    (r"E0382\b|use of moved value",
     "The value was moved before this use. Call `.clone()` before the first move, or pass a reference `&value`.", None),
    (r"E0308\b[^\n]*(?:IntoResponse|StatusCode|Json<)",
     "axum: every branch of a handler must return the same type. Use `(StatusCode, Json<serde_json::Value>)` in all "
     "branches, or end each branch with `.into_response()` and return `axum::response::Response`.", None),
    (r"could not find `Server` in `axum`|axum::Server\b",
     "axum 0.7 and later have no `axum::Server`. Start the server with "
     "`let listener = tokio::net::TcpListener::bind(addr).await?; axum::serve(listener, app).await?;`.", None),
    (r"Path segments must not start with `:`|Path parameters must use braces|Captures? must be",
     "axum 0.8 writes path parameters in braces: `.route(\"/leads/{{id}}/status\", ...)`. Change every `/:id` to `/{{id}}`.", None),
    (r"can't compare `[^`]*Value` with `[^`]*StatusCode`|can't compare `[^`]*StatusCode` with `[^`]*Value`",
     "Compare the status and the body apart: `assert_eq!(resp.status(), StatusCode::OK);` then read the body "
     "as JSON with `let v: serde_json::Value = resp.json().await?;` and check its fields.", None),
    (r"no method named `query_map` found for [^\n]*(?:Connection|MutexGuard)",
     "rusqlite: `query_map` belongs to a prepared statement. Write `let conn = state.db.lock().unwrap(); "
     "let mut stmt = conn.prepare(sql)?; let rows = stmt.query_map(params, |r| ...)?.collect::<Result<Vec<_>, _>>()?;`.", None),
    (r"E0603\]: function `(\w+)` is private",
     "`{0}` is private. Add `pub` to `fn {0}` in the file that defines it.", None),
    (r"Router<\w+>: [^\n]*Service<IncomingStream",
     "axum: `serve` takes a router with its state already set. Call `.with_state(state)` on the router and pass that to `axum::serve`.", None),
    (r"comparison operators cannot be chained",
     "In an expression Rust needs `::` before generic arguments: `.collect::<Vec<_>>()`, `.parse::<i64>()`, `Vec::<T>::new()`.", None),
    (r"method `into_iter` exists for struct `Rows",
     "rusqlite: `stmt.query(...)` returns `Rows`, which is no iterator. Use `stmt.query_map(params, |r| ...)?"
     ".collect::<Result<Vec<_>, _>>()?`, or loop with `while let Some(row) = rows.next()? {{ ... }}`.", None),
    (r"expected item after doc comment",
     "A `///` doc comment must sit right above a fn, struct or other item. Delete it or turn it into a `//` comment.", None),
    (r"unclosed delimiter|unexpected closing delimiter",
     "A brace is missing or extra. Write the whole file again with write_file and check that every `{{` has its `}}`.", None),
    (r"E0063\]: missing fields? `(\w+)`[^\n]*in initializer of `(?:\w+::)*(\w+)`",
     "A struct got a new field `{0}`, and every `{1} {{ ... }}` literal must set it, tests included. "
     "Find them with `grep -rn '{1} {{' src tests` and add the field in each one.", None),
]
E0063_SITE_RX = re.compile(r"error\[E0063\][^\n]*\n\s*-->\s*([^\s:]+):\d+|^\s*([^\s:]+\.rs):\d+:\d+: error\[E0063\]", re.M)


def rust_hints(err: str, limit: int = 4) -> tuple[list[str], set[str]]:
    hints, files = [], set()
    for rx, fix, extra in RUST_HINTS:
        m = re.search(rx, err or "")
        if m:
            hints.append(fix.format(*(m.groups() or ("",))))
            if extra:
                files.add(extra)
        if len(hints) >= limit:
            break
    files |= {a or b for a, b in E0063_SITE_RX.findall(err or "")}  # each struct literal to fix, often in tests the task does not own
    return hints, files


def investigate(root: pathlib.Path, err: str, limit: int = 3500) -> dict:
    """Do what a person does with a repeated error and return the facts, the files they live in, and the next step."""
    root = root.resolve()
    out, files, seen, targets = [], set(), set(), []
    sites = []
    for rx in SITE_RX:
        for m in rx.finditer(err or ""):
            p = pathlib.Path(m.group(1))
            p = p if p.is_absolute() else root / p
            if p.exists() and (p.resolve(), int(m.group(2))) not in seen:
                seen.add((p.resolve(), int(m.group(2))))
                sites.append((p.resolve(), int(m.group(2))))
    local = [(p, n) for p, n in sites if str(p).startswith(str(root)) and "/target/" not in str(p)]
    library = [(p, n) for p, n in sites if not str(p).startswith(str(root))]
    srcs = [(f, f.read_text(encoding="utf-8", errors="ignore")) for f, _ in _source_files(root)]
    for p, n in local[:3]:
        rel = p.relative_to(root)
        files.add(str(rel))
        out.append(f"ERROR SITE {rel}:{n}\n{_signature(p, n, before=1, after=2)}")
        line = (p.read_text(encoding="utf-8", errors="ignore").splitlines() + [""])[n - 1]
        for name in dict.fromkeys(re.findall(r"\b([A-Za-z_]\w{2,})\s*\(", line)):
            if name in KEYWORDS:
                continue
            for f, text in srcs:
                m = re.search(r"^[ \t]*" + DEF_RX.format(name=re.escape(name)), text, re.M)
                if m:
                    ln = text[:m.start()].count("\n") + 1
                    frel = str(pathlib.Path(f).resolve().relative_to(root))
                    files.add(frel)
                    tline = text.splitlines()[ln - 1].strip() if ln - 1 < len(text.splitlines()) else ""
                    if tline and not any(t["text"] == tline for t in targets):
                        targets.append({"file": frel, "line": ln, "text": tline})
                    out.append(f"`{name}` on that line is built here, {frel}:{ln}. Its signature decides the type the error talks about:\n"
                               + _signature(pathlib.Path(f), ln, after=2))
                    break
    tm = TRAIT_RX.search(err or "") or NOT_IMPL_RX.search(err or "")
    deps = _dep_roots(root, err)
    if tm:
        have = tm.group(1).split("::")[-1] + (tm.group(2) or "")
        trait = tm.group(3).split("::")[-1]
        arg = tm.group(4).split("::")[-1] if tm.re is TRAIT_RX else ""
        impls = []
        for d in deps:
            try:
                r = subprocess.run(["grep", "-rnE", rf"impl\b.*\b{re.escape(trait)}<[^>]*{re.escape(arg)}.*\bfor\b", str(d)],
                                   capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                continue
            impls += [l.split(str(d) + "/", 1)[-1].strip()[:200] for l in r.stdout.splitlines()[:8]]
        if impls:
            out.append(f"Your value has type `{have}`. The library implements `{trait}` only for these types:\n"
                       + "\n".join(impls) + f"\nCompare `{have}` with them. Change the code that creates the value so it has one of these types.")
    for p, n in library[:2]:
        try:
            ll = p.read_text(encoding="utf-8", errors="ignore").splitlines()
            n = next((i + 1 for i in range(n - 1, max(-1, n - 15), -1)
                      if re.match(r"\s*(pub(\([^)]*\))?\s+)?(async\s+)?(fn|func|def|function)\b", ll[i])), n)
        except OSError:
            pass
        ex = _doc_example(p, n)
        out.append(f"LIBRARY {p.name}:{n} (the function you call):\n{_signature(p, n, before=0, after=8)}"
                   + (f"\nThe library's own example:\n{ex}" if ex else ""))
    hints, hfiles = rust_hints(err)
    if hints:
        out.append("KNOWN FIXES for these Rust errors:\n" + "\n".join(f"- {h}" for h in hints))
        files |= {f for f in hfiles if (root / f).exists()}
    if not out:
        return {"text": "", "files": [], "targets": []}
    text = ("INVESTIGATION (facts from your code and from the library source):\n\n" + "\n\n".join(out)
            + "\n\nBefore editing, write one sentence: which line creates the wrong type or value. Fix THAT line. "
              "It is often a signature in another function, far from where the error is reported.")
    return {"text": text[:limit], "files": sorted(files), "targets": targets if tm else []}


STUB_RX = re.compile(r"\bstub\b|placeholder|todo!\(|unimplemented!\(|NOT_IMPLEMENTED|NotImplemented|not implemented|"
                     r"in production this would|panic\(\"(?:todo|not implemented)", re.I)


def find_stubs(root: pathlib.Path, limit: int = 8) -> list[dict]:
    """Lines in product code that say the real work is still missing."""
    hits = []
    for f, rel in _source_files(root):
        if re.search(r"(^|/)tests?(/|_)|_test\.|\.test\.|(^|/)test_", str(rel)):
            continue
        text = f.read_text(encoding="utf-8", errors="ignore")
        for i in fake_store_lines(str(rel), text):
            hits.append({"file": str(rel), "line": i, "text": text.splitlines()[i - 1].strip() + "  (in-memory store: data is lost on exit)"})
        for i, line in enumerate(text.splitlines(), 1):
            if STUB_RX.search(line):
                hits.append({"file": str(rel), "line": i, "text": line.strip()})
                if len(hits) >= limit:
                    return hits
    return hits


def investigate_runtime(root: pathlib.Path, task: dict, probe: bool = True) -> dict:
    """A test fails with no compiler error: start the real program and look for code left as a stub."""
    out, files, targets = [], set(), []
    if probe and (task.get("must_serve") or task.get("must_route")):
        msg = check_serves(root, timeout=40)
        if msg:
            head, _, body = msg.partition("\n")
            keep = [l for l in body.splitlines() if l.strip() and not re.match(r"\s*(warning|\||-->|=|\d+\s*\||Compiling|Finished|Running|\^)", l)
                    and not l.startswith(" ")]
            out.append("RUNNING THE PROGRAM: " + head + ("\n" + "\n".join(keep[-8:]) if keep else ""))
            # Find where the program prints that message: the code around it shows the cause.
            for l in keep[-3:]:
                frag = l.split(":")[0].strip()
                if len(frag) < 6:
                    continue
                for f, rel in _source_files(root):
                    text = f.read_text(encoding="utf-8", errors="ignore")
                    i = text.find(frag)
                    if i >= 0:
                        ln = text[:i].count("\n") + 1
                        files.add(str(rel))
                        out.append(f"That message is printed at {rel}:{ln}. The code before it:\n" + _signature(f, ln, before=10, after=1))
                        break
    stubs = find_stubs(root)
    if stubs:
        # Placeholder endpoints (501 responses) are later tasks' work. Only a stub that skips the real work is a cause.
        targets = [h for h in stubs if not re.search(r"NOT_IMPLEMENTED|NotImplemented|501", h["text"])]
        files |= {h["file"] for h in stubs}
        out.append("STUBS LEFT IN THE PRODUCT CODE (the real work is missing here):\n"
                   + "\n".join(f"{h['file']}:{h['line']}: {h['text']}" for h in stubs)
                   + "\nA test cannot pass while the code it calls is a stub. Replace these lines with the real code.")
    if not out:
        return {"text": "", "files": [], "targets": []}
    return {"text": "INVESTIGATION (the program itself, outside the test):\n\n" + "\n\n".join(out),
            "files": sorted(files), "targets": targets}


def untouched_targets(root: pathlib.Path, targets: list[dict]) -> list[dict]:
    """Lines the investigation named as the cause that are still exactly as they were."""
    left = []
    for t in targets or []:
        try:
            lines = [l.strip() for l in (root / t["file"]).read_text(encoding="utf-8", errors="ignore").splitlines()]
        except OSError:
            continue
        if t["text"] in lines:
            left.append(t)
    return left


def target_nudge(left: list[dict]) -> str:
    return ("[forge] You did not change the line the investigation found as the cause:\n"
            + "\n".join(f"{t['file']}:{t['line']}: {t['text']}" for t in left)
            + "\nThe wrong type is made on that line. Change that line first, then build again.")


def investigation_files(task: dict) -> list[str]:
    return sorted({t["file"] for t in task.get("investigation_targets") or []} | set(task.get("investigation_files") or []))


def test_only_nudge(written: set[str], cause_files: list[str]) -> str:
    """The worker edited only tests while the cause is in product code: send it back to the product."""
    prod = [f for f in cause_files if not TEST_PATH.search(f)]
    if not written or not prod or not all(TEST_PATH.search(f) for f in written):
        return ""
    return ("[forge] You changed only tests (" + ", ".join(sorted(written)) + "). The cause is in product code: "
            + ", ".join(prod) + ". Fix the product there. Do not change the test to work around the bug.")


def inv_text(task: dict) -> str:
    return ("\n\n" + task["investigation"]) if task.get("investigation") else ""


def with_diagnosis(err: str, kind: str | None = None) -> str:
    kind = kind or diagnose_failure(err)
    known = error_hints(err)
    return f"DIAGNOSIS: {kind}. {FAILURE_HINTS[kind]}\n" + (f"{known}\n" if known else "") + f"\n{err}"


# A grep for errors followed by `&& exit 1` fails the verify when there is NO error: grep exits 1 on no match.
INVERTED_GREP_RX = re.compile(r"grep\s+-\w*q\w*\s+(?:-\w+\s+)*['\"][^'\"]*(?:error|fail|panic)[^'\"]*['\"][^;&|]*&&\s*(?:\{[^}]*)?exit\s+1", re.I)


def verify_cmd_faults(vc: str, stack_id: str, task: dict, root: pathlib.Path | None = None) -> list[str]:
    """Verify commands that fail whatever the code does. Found in dealerline-5, where they cost about a third of
    all failed attempts."""
    out = []
    try:
        if subprocess.run(["bash", "-n", "-c", vc], capture_output=True, timeout=10).returncode:
            out.append("verify_cmd is not valid shell (bash -n fails). Write a plain command chain.")
    except (OSError, subprocess.SubprocessError):
        pass
    m = INVERTED_GREP_RX.search(vc)
    if m and "||" not in vc[m.end():m.end() + 40] and not re.search(r"!\s*grep\s+[^|]*$", vc[:m.start() + 6]):
        out.append(f"verify_cmd fails when there is no error: `{m.group(0)[:80]}` exits 1 when grep finds nothing. "
                   "Use the exit code of the tool itself (cargo check && cargo test ...).")
    if stack_id == "rust" and re.search(r"failures:\s*0", vc):
        out.append("verify_cmd greps for 'failures: 0', which cargo never prints. Use the exit code of cargo test.")
    if stack_id == "rust" and root is not None:
        owned = {str(f).lstrip("./") for f in task.get("files_owned") or []}
        for name in re.findall(r"--test\s+([\w-]+)", vc):
            rel = f"tests/{name}.rs"
            if not (root / rel).exists() and not (root / "tests" / name / "main.rs").exists() and rel not in owned:
                out.append(f"verify_cmd runs `cargo test --test {name}`, but {rel} does not exist and the task does not own it.")
    return out


def validate_plan_tasks(tasks: list[dict], stack_id: str = "generic", root: pathlib.Path | None = None) -> list[str]:
    """Static checks on the Architect output. Returns human-readable issues to feed back for a retry.
    Generic checks run for every stack. Node-specific checks run only for node stacks."""
    issues = []
    runner = STACKS.get(stack_id, {}).get("test_runner")
    for t in tasks:
        vc = (t.get("verify_cmd") or "").strip()
        owned_accept = [f for f in (t.get("files_owned") or []) if str(f).lstrip("./").startswith("acceptance/")]
        if owned_accept:
            issues.append(f"{t['id']}: owns {', '.join(owned_accept)}. The acceptance/ folder belongs to the QA role; tasks never edit it.")
        if vc in ("", "true", ":"):
            issues.append(f"{t['id']}: verify_cmd is empty or trivial. It must call the toolchain's real check.")
        elif writes_files(vc):
            issues.append(f"{t['id']}: verify_cmd writes files (`{writes_files(vc)}`). A verify only checks. "
                          "The worker writes the code; the verify runs tests on it.")
        elif is_weak_verify(vc):
            issues.append(f"{t['id']}: verify_cmd only checks that files or text exist. It must run a test of the behavior.")
        elif runner and not re.search(runner, vc):
            issues.append(f"{t['id']}: verify_cmd must run a test file with the {stack_id} test runner. {TEST_RULE}")
        if vc:
            issues += [f"{t['id']}: {x}" for x in verify_cmd_faults(vc, stack_id, t, root)]
        if stack_id == "node" and re.search(r"\.ts\b", vc) and "tsx" not in vc:
            issues.append(f"{t['id']}: verify_cmd requires a .ts file with plain node. Use the .js path only.")
        if stack_id.startswith("node") and "node -e" in vc and re.search(r"\b0x[0-9A-Fa-f]+\s*,\s*[A-Za-z_]\w*\b", vc):
            issues.append(f"{t['id']}: verify_cmd has a bare identifier inside a byte array. Use hex literals only.")
        if stack_id.startswith("node") and re.search(r"Buffer\.from\(\[[^\]]*['\"]", vc):
            issues.append(f"{t['id']}: verify_cmd puts strings inside a byte array. Use numeric bytes only.")
    return issues


def _parse_json_obj(text: str) -> dict:
    obj = extract_json_block(text)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def dependency_context(root: pathlib.Path, tasks: list[dict], task: dict, per_file: int = 2500, total: int = 9000) -> str:
    """Current code of files owned by the task's direct dependencies, so the worker sees real export names."""
    by_id = {t["id"]: t for t in tasks}
    seen, parts, size = set(task.get("files_owned") or []), [], 0
    for dep_id in task.get("depends_on") or []:
        for rel in (by_id.get(dep_id) or {}).get("files_owned") or []:
            p = root / rel
            if rel in seen or not p.is_file():
                continue
            seen.add(rel)
            chunk = f"--- {rel} ---\n{p.read_text(encoding='utf-8', errors='ignore')[:per_file]}"
            if size + len(chunk) > total:
                return "\n\n".join(parts)
            parts.append(chunk)
            size += len(chunk)
    return "\n\n".join(parts)


def capture_attempt_diff(root: pathlib.Path, limit: int = 4000) -> str:
    """What the worker wrote in its failed attempts, taken before rollback, so split and rewrite can learn from it."""
    _, diff, _ = run_sh("git diff", root)
    _, untracked, _ = run_sh("git ls-files --others --exclude-standard -- . ':!.forge'", root)
    parts = [diff.strip()]
    for rel in untracked.split():
        p = root / rel
        if p.is_file():
            parts.append(f"--- new file {rel} ---\n{p.read_text(encoding='utf-8', errors='ignore')[:1500]}")
    return "\n".join(x for x in parts if x)[:limit] or "(no changes)"


def owned_snippets(root: pathlib.Path, task: dict, limit: int = 3000) -> str:
    parts = []
    for rel in task.get("files_owned") or []:
        p = root / rel
        if p.is_file():
            parts.append(f"--- {rel} (current) ---\n{p.read_text(encoding='utf-8', errors='ignore')[:limit]}")
    return "\n\n".join(parts) or "(no owned files exist yet)"


def repair_verify(root: pathlib.Path, api_url: str, model: str, task: dict, err: str) -> str:
    """Ask the Architect for a corrected verify_cmd only. Returns the new command."""
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    files = "\n".join(list_project_files(root))
    stack = resolve_stack(root)
    sys_prompt = (
        "You repair a broken verification command. The worker's code may be fine; the verify command is wrong.\n"
        'Output ONLY a JSON object: {"verify_cmd": "..."}.\n'
        f"Stack: {stack['id']}. {stack['rules']} "
        "The command must exit 0 on success and terminate (no servers left running). It runs in the project root."
        + (f"\n{planner_lessons()}" if planner_lessons() else "")
    )
    user_prompt = (
        f"Shared Contract:\n{contract[:3000]}\n\nProject files:\n{files[:2000]}\n\n"
        f"Task [{task['id']}]: {task['title']}\n{task['description'][:1500]}\n\n"
        + (f"Measured on the real program (the new description must follow it):\n{task['evidence'][:2500]}\n\n"
           if task.get("evidence") else "")
        + f"Current code of owned files (use the real export shapes, do not guess):\n{owned_snippets(root, task)}\n\n"
        f"Broken verify_cmd:\n{task['verify_cmd']}\n\nIts error:\n{err[:1500]}\n\nReturn ONLY the JSON object."
    )
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}], max_tokens=2048)
    new_cmd = _parse_json_obj(msg.get("content") or "").get("verify_cmd", "")
    if not new_cmd.strip():
        raise ValueError("repair returned empty verify_cmd")
    return new_cmd.strip()


def rewrite_task(root: pathlib.Path, api_url: str, model: str, task: dict, err: str, attempt_diff: str = "") -> dict:
    """Last ladder step before BLOCKED: the Architect rewrites description and verify_cmd together."""
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    files = "\n".join(list_project_files(root))
    stack = resolve_stack(root)
    sys_prompt = (
        "You rewrite a task that keeps failing. Make the description concrete and small, and make the verify_cmd "
        f"a fast, valid, terminating check for stack {stack['id']}. {stack['rules']} Keep the same files_owned.\n"
        'Output ONLY a JSON object: {"description": "...", "verify_cmd": "..."}.'
        + (f"\n{planner_lessons()}" if planner_lessons() else "")
    )
    user_prompt = (
        f"Shared Contract:\n{contract[:3000]}\n\nProject files:\n{files[:2000]}\n\n"
        f"Task [{task['id']}]: {task['title']}\n{task['description'][:1500]}\n\n"
        + (f"Measured on the real program (the new description must follow it):\n{task['evidence'][:2500]}\n\n"
           if task.get("evidence") else "")
        + f""
        f"Current code of owned files (use the real export shapes, do not guess):\n{owned_snippets(root, task)}\n\n"
        f"Current verify_cmd:\n{task['verify_cmd']}\n\nLast error:\n{err[:2000]}\n\n"
        f"What the worker wrote before rollback:\n{attempt_diff[:3000] or '(nothing)'}\n\nReturn ONLY the JSON object."
    )
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}], max_tokens=4096)
    obj = _parse_json_obj(msg.get("content") or "")
    if not obj.get("description") or not obj.get("verify_cmd"):
        raise ValueError("rewrite missing description or verify_cmd")
    return obj


def replan_blocked(root: pathlib.Path, api_url: str, model: str, tasks: list[dict]) -> list[str]:
    """Every remedy failed on these nodes. The Architect plans a different approach for each, in place."""
    done = []
    for task in [t for t in tasks if t.get("status") == "blocked"]:
        dup = duplicate_of(task, tasks)
        if dup:  # another open task builds the same routes: drop this one, do not plan a second copy
            task["status"] = "split"
            task["superseded_by"] = dup["id"]
            supersede_dependencies(tasks, task, dup)
            log_event(root, "task_superseded", {"id": task["id"], "by": dup["id"], "routes": claimed_routes(task)})
            done.append(task["id"])
            continue
        err = (f"REPLAN: this task failed every remedy (repair, split and rewrite). Take a different approach. "
               f"Do not reuse the same verify_cmd.\n\n{task.get('last_error', '')}")
        try:
            children = split_task_recursively(root, api_url, model, task, err, "")
        except Exception as e:
            print(f"[forge] replan failed for {task['id']}: {e}", flush=True)
            children = []
        if not children:
            continue
        for c in children:
            c["depth"] = task.get("depth", 0)  # a new approach gets the full ladder again
        if task.get("carry_in"):
            children[0]["carry_in"] = task.pop("carry_in")
        task["status"] = "split"
        task["replanned"] = True
        idx = tasks.index(task)
        tasks[idx + 1: idx + 1] = children
        rewire_dependencies(tasks, task["id"], children[-1]["id"])
        done.append(task["id"])
    return done


def duplicate_of(task: dict, tasks: list[dict]) -> dict | None:
    """An open task that claims every route this task claims. Two tasks building one route fight over the same code."""
    mine = set(claimed_routes(task))
    if not mine:
        return None
    words = lambda t: set(re.findall(r"[a-z]{4,}", (t.get("title") or "").lower()))
    found = [t for t in tasks
             if t is not task and t.get("status") in ("pending", "in_progress") and mine <= set(claimed_routes(t))]
    return max(found, key=lambda t: len(words(t) & words(task)), default=None)  # the closest title does the same job


def _ancestors(tasks: list[dict], tid: str) -> set[str]:
    by = {t["id"]: t for t in tasks}
    seen, stack = set(), list((by.get(tid) or {}).get("depends_on") or [])
    while stack:
        d = stack.pop()
        if d not in seen:
            seen.add(d)
            stack += (by.get(d) or {}).get("depends_on") or []
    return seen


def supersede_dependencies(tasks: list[dict], task: dict, dup: dict):
    """Tasks that waited for `task` now wait for `dup`. A task that `dup` itself waits for cannot wait for `dup`:
    that is a cycle and nothing runs. It inherits `task`'s own dependencies."""
    before = _ancestors(tasks, dup["id"]) | {dup["id"]}
    own = [d for d in task.get("depends_on") or [] if d != dup["id"]]
    for t in tasks:
        deps = t.get("depends_on") or []
        if task["id"] not in deps:
            continue
        repl = [d for d in own if d != t["id"]] if t["id"] in before else [dup["id"]]
        new = []
        for d in deps:
            for x in (repl if d == task["id"] else [d]):
                if x not in new and x != t["id"]:
                    new.append(x)
        t["depends_on"] = new


def break_dependency_cycles(tasks: list[dict]) -> list[str]:
    """Open tasks that wait for each other never run. Drop the edge that closes each cycle."""
    by = {t["id"]: t for t in tasks}
    fixed = []
    for t in tasks:
        if t.get("status") not in ("pending", "in_progress"):
            continue
        for d in list(t.get("depends_on") or []):
            if d == t["id"] or t["id"] in _ancestors(tasks, d):
                t["depends_on"] = [x for x in t["depends_on"] if x != d]
                fixed.append(f"{t['id']}->{d}")
    return fixed


def rewire_dependencies(tasks: list[dict], parent_id: str, last_child_id: str):
    """Any task depending on a split parent now depends on its final child node."""
    for t in tasks:
        deps = t.get("depends_on") or []
        if parent_id in deps:
            t["depends_on"] = [last_child_id if d == parent_id else d for d in deps]


# =========================
# PHASE 1: ARCHITECT (PLAN)
# =========================
def run_plan(root: pathlib.Path, api_url: str, model: str, idea_text: str, stack_override: str | None = None):
    ensure_git(root)
    fdir = forge_dir(root)
    (fdir / "IDEA.md").write_text(idea_text, encoding="utf-8")
    stack = resolve_stack(root, idea_text, stack_override)
    save_stack(root, stack["id"])
    print(f"[forge:plan] Stack: {stack['id']}", flush=True)

    existing_files = list_project_files(root)
    sys_prompt = (
        "You are a Staff Software Architect designing a rock-solid, local-first implementation plan "
        "using Dijkstra's stepwise refinement and divide-and-conquer.\n"
        "Output ONLY a single valid JSON object with keys:\n"
        '  "spec_md": string (clear architecture & feature specification),\n'
        '  "contract_md": string (exact shared API routes, JSON payloads, status enums, exported functions, file paths),\n'
        '  "smoke_cmd": string (optional). One shell command that starts the product the way a user would, calls one real entry point, '
        'prints the result, and exits. Use "" when the project has no runnable entry point yet.\n'
        '  "run_cmd": string. Shell command that starts the server in the foreground (e.g. "go run ./cmd/server"). It must not set PORT, DATA_DIR or DB_PATH: the caller sets them. "" for a CLI.\n'
        '  "cli_cmd": string. Shell command that runs the CLI, arguments are appended. "" for a server.\n'
        '  "tasks": array of 4 to 10 ATOMIC, sequentially ordered tasks. Each task MUST have:\n'
        '    - "id": "T1", "T2", ...\n'
        '    - "title": short imperative title\n'
        '    - "description": exact self-contained instructions (max 1-2 files owned per task)\n'
        '    - "depends_on": list of prior task IDs\n'
        '    - "files_owned": list of relative file paths this task creates/edits\n'
        '    - "verify_cmd": a fast, deterministic shell command executed directly in the project root (never cd to an absolute path) returning exit 0 ONLY if this task works '
        f'(e.g. "{stack["verify_example"]}"). NEVER use `cd /tmp && cp ...` or commands that hang/listen forever.\n'
        '    - "complexity": 1 to 10, how hard this task is for a small local model working alone\n'
        "CRITICAL RULES:\n"
        f"- Product interface: {SERVER_RULE}\n"
        "- Prefer zero external dependencies or standard toolchains already installed.\n"
        f"- Stack rules ({stack['id']}): {stack['rules']}\n"
        f"- Tests: {TEST_RULE}\n"
        "- T1 is a walking skeleton: the real entry point, the command dispatcher with EVERY command of the product "
        "registered (bodies may return 'not implemented'), the server listening on $PORT with GET /health when the product "
        "has HTTP, and one test that runs. Every later task fills in one feature on top of it and never adds a second entry point.\n"
        "- A task that adds a source file also owns the file that registers it (the parent module, the package index or the router).\n"
        "- Keep each task small enough for a focused local coding worker with a fresh 4K-token context."
        + (f"\n- {fq.lessons_block(stack['id'])}" if fq.lessons_block(stack["id"]) else "")
        + (f"\n- {planner_lessons()}" if planner_lessons() else "")
    )
    user_prompt = (
        f"Project Idea:\n{idea_text}\n\n"
        f"Existing files in workspace:\n{chr(10).join(existing_files) or '(empty)'}\n\n"
        "Return ONLY the JSON object."
    )

    print(f"[forge:plan] Calling Architect ({model})...", flush=True)
    usage, dt = {}, 0.0
    tasks, issues = [], []
    plan = {}
    for plan_try in range(1, 4):
        prompt = user_prompt
        if issues:
            prompt += "\n\nYour previous plan had these problems, fix them all:\n- " + "\n- ".join(issues)
        msg, _, usage, dt = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}], max_tokens=8192)
        try:
            cand = extract_json_block(msg.get("content") or "")
        except Exception:
            cand = None
        if not isinstance(cand, dict) or not cand.get("tasks") or not cand.get("spec_md") or not cand.get("contract_md"):
            issues = ["Return ONE JSON object with spec_md, contract_md, run_cmd, cli_cmd, smoke_cmd and a non-empty tasks array."]
            append_progress(root, f"Plan try {plan_try} was not a usable JSON plan.")
            continue
        plan = cand
        tasks = [{
            "id": raw["id"],
            "title": raw["title"],
            "description": raw["description"],
            "depends_on": raw.get("depends_on") or [],
            "files_owned": raw.get("files_owned") or [],
            "verify_cmd": raw.get("verify_cmd") or "true",
            "complexity": _int(raw.get("complexity")),
            "depth": 0,
            "status": "pending",
            "attempts": 0,
            "max_attempts": 3,
        } for raw in plan.get("tasks", []) if isinstance(raw, dict) and raw.get("id") and raw.get("title")]
        issues = validate_plan_tasks(tasks, stack["id"])
        if issues:
            append_progress(root, f"Plan try {plan_try} rejected by static checks: {'; '.join(issues)[:300]}")
            continue
        try:
            review = review_plan(api_url, model, idea_text, plan, tasks, stack)
        except Exception as e:
            print(f"[forge:plan] plan review failed, keeping the plan: {e}", flush=True)
            review = []
        log_event(root, "spec_reviewed", {"try": plan_try, "issues": len(review)})
        if not review or plan_try == 3:
            break
        issues = [f"Reviewer: {x}" for x in review]
        append_progress(root, f"Plan try {plan_try} sent back by the reviewer: {'; '.join(review)[:300]}")
    if not tasks or not plan:
        raise RuntimeError("the Architect did not produce a usable plan in 3 tries")

    (fdir / "SPEC.md").write_text(plan["spec_md"], encoding="utf-8")
    (fdir / "CONTRACT.md").write_text(plan["contract_md"], encoding="utf-8")

    mark_skeleton(tasks, plan.get("run_cmd", ""))
    save_tasks(root, {"milestone": 1, "tasks": tasks})
    save_gate_fields(root, smoke_cmd=plan.get("smoke_cmd", ""), run_cmd=plan.get("run_cmd", ""), cli_cmd=plan.get("cli_cmd", ""))
    log_event(root, "plan_created", {"model": model, "dt_s": dt, "task_count": len(tasks), "usage": usage})
    append_progress(root, f"Architect ({model}) created plan with {len(tasks)} atomic tasks in {dt}s.")
    git_commit_all(root, f"forge(plan): SPEC, CONTRACT, and {len(tasks)}-task DAG")
    print(f"[forge:plan] Created {len(tasks)} tasks in {dt}s -> .forge/tasks.json", flush=True)
    # QA writes black-box acceptance tests before any code exists. A failure here never blocks the build.
    try:
        write_acceptance_tests(root, api_url, model, stack, idea_text)
    except Exception as e:
        append_progress(root, f"QA could not write acceptance tests: {e}")
        print(f"[forge:qa] skipped: {e}", flush=True)


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def review_plan(api_url: str, model: str, idea_text: str, plan: dict, tasks: list[dict], stack: dict) -> list[str]:
    """An independent read of the plan against the idea. Returns real problems only; empty means sound."""
    sys_prompt = (
        "You are a strict reviewer of an implementation plan made by another architect. Compare it with the product idea.\n"
        'Output ONLY JSON: {"issues": ["one sentence per problem"]}. Report only real problems:\n'
        "- a feature or goal in the idea that no task builds\n"
        "- a contradiction between SPEC, CONTRACT and tasks (names, routes, files)\n"
        "- a server product without run_cmd, or a CLI without cli_cmd\n"
        "- a task too big for one small model, or tasks out of dependency order\n"
        'Return {"issues": []} when the plan is sound. Never ask for polish or extra features.'
    )
    summary = "\n".join(f"{t['id']} [{t['complexity']}/10] {t['title']} | files: {', '.join(t['files_owned'])} | deps: {t['depends_on']}"
                        for t in tasks)
    user = (f"IDEA:\n{idea_text[:4000]}\n\nSPEC:\n{plan.get('spec_md', '')[:3000]}\n\nCONTRACT:\n{plan.get('contract_md', '')[:3000]}\n\n"
            f"run_cmd: {plan.get('run_cmd') or '(none)'} | cli_cmd: {plan.get('cli_cmd') or '(none)'}\n\nTASKS:\n{summary}\n\n"
            "Return ONLY the JSON object.")
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}], max_tokens=2048)
    obj = _parse_json_obj(msg.get("content") or "")
    return [str(x)[:300] for x in (obj.get("issues") or []) if str(x).strip()][:8]


HARNESS_API = (
    "Harness API (acceptance/_forge_harness.py, already written, import it):\n"
    "  from _forge_harness import AppTest, run_cli\n"
    "  class Looks(AppTest):            # one running app per class, started with run_cmd on a free $PORT\n"
    "      def test_create(self):\n"
    "          status, body = self.app.post('/api/looks', {...})   # body is parsed JSON when the reply is JSON\n"
    "  self.app.get(path) / post(path, dict) / put / patch / delete(path) -> (status, body)\n"
    "  self.app.upload(path, field, filename, content_bytes, content_type, fields={}) -> (status, body)\n"
    "  self.app.headers  # dict of the last response headers, lower-case keys (e.g. self.app.headers['location'])\n"
    "  Redirects are NOT followed: a 302 comes back as status 302.\n"
    "  The harness starts the app itself. Never call run_cmd, never set PORT, never start servers in a test.\n"
    "  run_cli('args', input_text=None) -> (exit_code, output)   # for CLI products. args are the arguments only,\n"
    "      without the program name: run_cli('add --name x'), never run_cli('myapp add --name x').\n"
)
HTTP_HINT = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+/|\bHTTP\b|\bserve\b|\$PORT\b|\blisten", re.I)


HARNESS_APP_API = {"get", "post", "put", "patch", "delete", "upload", "request", "headers", "base", "port"}


def _qa_files(obj) -> list[dict]:
    files = obj.get("files") if isinstance(obj, dict) else obj
    return [f for f in (files or []) if isinstance(f, dict) and f.get("path") and f.get("content")]


def _check_test_file(path: str, content: str, gate: dict | None = None) -> str | None:
    if not re.fullmatch(r"acceptance/test_[a-z0-9_]+\.py", path):
        return f"{path}: name it acceptance/test_<area>.py"
    try:
        compile(content, path, "exec")
    except SyntaxError as e:
        return f"{path}: SyntaxError line {e.lineno}: {e.msg}"
    if "def test_" not in content:
        return f"{path}: has no test methods"
    if re.search(r"skipTest|@unittest\.skip|pytest\.skip", content):
        return f"{path}: never skip a test"
    unknown = sorted(set(re.findall(r"self\.app\.(\w+)", content)) - HARNESS_APP_API)
    if unknown:
        return f"{path}: self.app has no {', '.join(unknown)}. Use only: {', '.join(sorted(HARNESS_APP_API))}"
    if re.search(r"\bsubprocess\b|\bos\.system\b|PORT=", content):
        return f"{path}: tests never start processes or set PORT; the harness starts the app"
    if gate is not None and "AppTest" in content and not gate.get("run_cmd"):
        return f"{path}: the product has no run_cmd, so AppTest cannot start it. Test it through run_cli only."
    return None


def ensure_run_cmd(root: pathlib.Path, api_url: str, model: str) -> str:
    """A product with HTTP routes needs run_cmd, or every HTTP acceptance test fails before it starts.
    When the plan left it empty, the Architect derives it from SPEC, CONTRACT and the CLI."""
    gate = load_gate(root)
    if gate.get("run_cmd"):
        return gate["run_cmd"]
    fd = forge_dir(root)
    docs = "\n".join((fd / n).read_text(encoding="utf-8") for n in ("SPEC.md", "CONTRACT.md") if (fd / n).exists())
    uses_app = any("AppTest" in f.read_text(encoding="utf-8") for f in fq.acceptance_files(root))
    if not (uses_app or HTTP_HINT.search(docs)):
        return ""
    sys_prompt = (
        "A product plan has HTTP routes but no command to start the server. Give the shell command that starts the "
        "server in the foreground from the project root. It must read the port from $PORT and must not set PORT, "
        f"DATA_DIR or DB_PATH. {SERVER_RULE}\n"
        'Output ONLY JSON: {"run_cmd": "..."} or {"run_cmd": ""} if the product has no HTTP server.'
    )
    user = (f"SPEC and CONTRACT:\n{docs[:6000]}\n\ncli_cmd: {gate.get('cli_cmd') or '(none)'}\n\n"
            f"Project files:\n{chr(10).join(list_project_files(root))[:1500]}\n\nReturn ONLY the JSON object.")
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}], max_tokens=4096)
    cmd = str(_parse_json_obj(msg.get("content") or "").get("run_cmd", "")).strip()
    if cmd:
        save_gate_fields(root, run_cmd=cmd)
        log_event(root, "run_cmd_derived", {"run_cmd": cmd[:200]})
        append_progress(root, f"The plan had HTTP routes but no run_cmd. Derived: `{cmd}`")
        print(f"[forge] derived run_cmd: {cmd}", flush=True)
    return load_gate(root).get("run_cmd", "")


def write_acceptance_tests(root: pathlib.Path, api_url: str, model: str, stack: dict, idea_text: str) -> int:
    """QA role: black-box tests from IDEA, SPEC and CONTRACT, written before any code. Workers cannot edit them."""
    try:
        ensure_run_cmd(root, api_url, model)
    except Exception as e:
        print(f"[forge] run_cmd check failed: {e}", flush=True)
    gate = load_gate(root)
    if not gate.get("run_cmd") and not gate.get("cli_cmd"):
        append_progress(root, "QA skipped: the plan declares no run_cmd or cli_cmd.")
        return 0
    fq.install_harness(root)
    spec = (forge_dir(root) / "SPEC.md").read_text(encoding="utf-8")
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    ctx = (f"IDEA:\n{idea_text[:9000]}\n\nSPEC:\n{spec[:6000]}\n\nCONTRACT:\n{contract[:8000]}\n\n"
           f"run_cmd: {gate.get('run_cmd') or '(none)'} | cli_cmd: {gate.get('cli_cmd') or '(none)'}")
    areas = acceptance_areas(api_url, model, ctx)
    good: list[dict] = []
    for area in areas:
        f = write_area_tests(api_url, model, ctx, area, gate, [g["path"] for g in good])
        if f:
            good.append(f)
    if not good:  # the area plan failed: one call for the whole product, the way it worked before
        f = write_area_tests(api_url, model, ctx, {"name": "product", "features": "every feature in the IDEA"}, gate, [])
        good = [f] if f else []
    for f in good:
        (root / f["path"]).write_text(f["content"], encoding="utf-8")
    n_tests = sum(f["content"].count("def test_") for f in good)
    fq.save_baseline(root)
    log_event(root, "acceptance_written", {"files": len(good), "tests": n_tests, "areas": [a["name"] for a in areas]})
    append_progress(root, f"QA wrote {n_tests} acceptance tests in {len(good)} file(s), one per feature area.")
    git_commit_all(root, f"forge(qa): {n_tests} black-box acceptance tests")
    print(f"[forge:qa] {n_tests} acceptance tests in {len(good)} file(s)", flush=True)
    return n_tests


MAX_AREAS = 8


def acceptance_areas(api_url: str, model: str, ctx: str) -> list[dict]:
    """Split the product into feature areas, so every feature in the idea gets tests and no single answer must hold them all."""
    sys_prompt = (
        "You are a QA lead. List the feature areas of this product so that together they cover EVERY feature in the IDEA. "
        f"Use 2 to {MAX_AREAS} areas. Each area has a snake_case name and the concrete behaviors to test "
        "(routes, CLI commands, rules, edge cases).\n"
        'Output ONLY JSON: {"areas": [{"name": "leads", "features": "..."}]}'
    )
    for _ in range(2):
        msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt},
                                                 {"role": "user", "content": ctx + "\n\nReturn ONLY the JSON object."}], max_tokens=6000)
        obj = _parse_json_obj(msg.get("content") or "")
        out, seen = [], set()
        for a in (obj.get("areas") or []) if isinstance(obj, dict) else []:
            if not isinstance(a, dict):
                continue
            name = re.sub(r"[^a-z0-9_]+", "_", str(a.get("name", "")).lower()).strip("_")[:40]
            if name and name not in seen and a.get("features"):
                seen.add(name)
                out.append({"name": name, "features": str(a["features"])[:1500]})
        if len(out) >= 2:
            return out[:MAX_AREAS]
    return []


def write_area_tests(api_url: str, model: str, ctx: str, area: dict, gate: dict, done: list[str]) -> dict | None:
    """One acceptance file for one feature area, checked by _check_test_file, up to 3 tries."""
    path = f"acceptance/test_{area['name']}.py"
    sys_prompt = (
        "You are a QA engineer. Write black-box acceptance tests for a product that does not exist yet.\n"
        "Python 3 standard library only (unittest). Talk to the product only through the harness below: HTTP or CLI.\n"
        "Rules: test the behavior the user cares about, one behavior per test; follow CONTRACT exactly (routes, payloads, "
        "status codes, CLI commands); create the data each test needs; never import the product's code; never skip; "
        f"3 to 8 tests, all in ONE file named {path}. Test only this area: {area['name']}.\n"
        f"{HARNESS_API}\n"
        f'Output ONLY JSON: {{"files": [{{"path": "{path}", "content": "..."}}]}}'
    )
    user = (f"{ctx}\n\nAREA {area['name']}: {area['features']}\n"
            + (f"Other areas already have their own files: {', '.join(done)}.\n" if done else "")
            + "Return ONLY the JSON object.")
    errors: list[str] = []
    for _ in range(3):
        prompt = user + ("\n\nFix these problems:\n- " + "\n- ".join(errors) if errors else "")
        msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}], max_tokens=12000)
        try:
            files = _qa_files(extract_json_block(msg.get("content") or ""))
        except Exception:
            files = []
        if not files:
            errors = ["Return exactly one test file."]
            continue
        f = {"path": path, "content": files[0]["content"]}
        err = _check_test_file(f["path"], f["content"], gate)
        if not err:
            return f
        errors = [err]
    return None


def acc_fingerprint(root: pathlib.Path) -> str:
    """The harness and the test files: a score measured with other ones does not compare with a new score."""
    h = hashlib.sha1(fq.HARNESS.encode())
    for f in fq.acceptance_files(root):
        h.update(f.name.encode() + f.read_bytes())
    return h.hexdigest()[:12]


def ar_last_passed(state: dict) -> int:
    hist = state.get("acc_hist") or []
    return hist[-1] if hist else 0


FAILED_TEST = re.compile(r"^(?:FAIL|ERROR): (test_\w+) \(([\w.]+)\)", re.M)


def passing_tests(root: pathlib.Path, ar: dict) -> set[str] | None:
    """module::test ids of the acceptance tests that passed, or None when the output does not say which."""
    declared = {f"{f.stem}::{n}" for f in fq.acceptance_files(root) for n in fq.test_names(f.read_text(encoding="utf-8"))}
    if ar.get("passed", 0) == 0:
        return set()
    if ar.get("passed") == ar.get("total"):
        return declared
    failed = {f"{m.group(2).split('.')[0]}::{m.group(1)}" for m in FAILED_TEST.finditer(ar.get("out", ""))}
    passing = declared - failed
    return passing if len(passing) == ar["passed"] else None


def acceptance_verdict(root: pathlib.Path, task: dict, state: dict) -> tuple[dict, str]:
    """After a task passes its verify and the gate: the black-box suite must not lose a test that passed before,
    and a task that closes a fix round must raise the score. Returns (acceptance result, error or "")."""
    ar = fq.run_acceptance(root)
    note_restored(root, ar)
    before = set(state.get("acc_pass") or [])
    now = passing_tests(root, ar)
    lost = sorted(before - now) if now is not None else []
    if state.get("acc_fp") != acc_fingerprint(root):
        # the harness or the tests changed since the last score: the old score is no reference, this one becomes it
        log_event(root, "acceptance_rebased", {"id": task["id"], "before": ar_last_passed(state), "now": ar["passed"]})
        lost, now = [], now if now is not None else set()
    elif lost or (now is None and ar["passed"] < ar_last_passed(state)):
        ar2 = fq.run_acceptance(root)  # one rerun, so a flaky test does not fail a good task
        now2 = passing_tests(root, ar2)
        lost2 = sorted(before - now2) if now2 is not None else []
        if not (lost2 or (now2 is None and ar2["passed"] < ar_last_passed(state))):
            ar, now, lost = ar2, now2, []
        else:
            ar, lost = ar2, lost2 or ["(the count dropped)"]
            return ar, ("ACCEPTANCE REGRESSION: these black-box tests passed before this task and fail now: "
                        f"{', '.join(lost[:15])}. Keep them passing.\n{ar['out'][-2500:]}")
    if task.get("raise_above") is not None and ar["passed"] <= task["raise_above"]:
        return ar, (f"ACCEPTANCE DID NOT MOVE: this task closes a fix round, so it is done only when more than "
                    f"{task['raise_above']} black-box tests pass. Now {ar['passed']}/{ar['total']}. Failing output:\n{ar['out'][-2500:]}")
    return ar, ""


def note_restored(root: pathlib.Path, ar: dict) -> None:
    if ar.get("restored"):
        log_event(root, "acceptance_restored", {"files": ar["restored"]})
        append_progress(root, f"Acceptance files changed outside QA were put back: {', '.join(ar['restored'])}")
        print(f"[forge] restored acceptance files: {', '.join(ar['restored'])}", flush=True)


def review_acceptance_tests(root: pathlib.Path, api_url: str, model: str, failing_out: str) -> int:
    """QA re-reads failing tests against CONTRACT. A test that contradicts the contract gets corrected; a correct one stays."""
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    current = "\n\n".join(f"--- {p.relative_to(root)} ---\n{p.read_text(encoding='utf-8')[:6000]}" for p in fq.acceptance_files(root))
    sys_prompt = (
        "You are the QA engineer who wrote these acceptance tests. They still fail after fix rounds.\n"
        "Decide for each failing test: if it contradicts CONTRACT (wrong route, payload, status code), correct the test. "
        "If it matches CONTRACT, keep it: the product is wrong, not the test. Never weaken a correct test, never skip. Keep every test method and its name; change only the body.\n"
        f"{HARNESS_API}\n"
        'Output ONLY JSON: {"files": [only the files you changed, full content], "notes": "one line"}'
    )
    user = f"CONTRACT:\n{contract[:5000]}\n\nTEST FILES:\n{current[:12000]}\n\nFAILING OUTPUT:\n{failing_out[-3000:]}\n\nReturn ONLY the JSON object."
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}], max_tokens=12000)
    obj = extract_json_block(msg.get("content") or "")
    changed = 0
    base = fq.load_baseline(root)
    for f in _qa_files(obj):
        old_text = base.get(f["path"]) or ((root / f["path"]).read_text(encoding="utf-8") if (root / f["path"]).exists() else "")
        if not old_text or _check_test_file(f["path"], f["content"], load_gate(root)):
            continue
        why = fq.weakens(old_text, f["content"])
        if why:  # a revision may correct a test, never drop one: the suite is the measure of done
            log_event(root, "acceptance_revision_refused", {"path": f["path"], "why": why})
            print(f"[forge:qa] refused revision of {f['path']}: it {why}", flush=True)
            continue
        (root / f["path"]).write_text(f["content"], encoding="utf-8")
        changed += 1
    if changed:
        fq.save_baseline(root)
        log_event(root, "acceptance_tests_revised", {"files": changed, "notes": str((obj or {}).get("notes", ""))[:200] if isinstance(obj, dict) else ""})
        append_progress(root, f"QA corrected {changed} acceptance test file(s) that contradicted the contract.")
        git_commit_all(root, f"forge(qa): correct {changed} acceptance test file(s)")
    return changed


PLANNER_LESSONS = "_planner"


def planner_lessons() -> str:
    items = fq.load_lessons(PLANNER_LESSONS)
    return ("Rules learned from earlier runs about task and command design (follow them):\n"
            + "\n".join(f"- {i}" for i in items)) if items else ""


def learn_planner_lesson(api_url: str, model: str, task: dict, old_cmd: str, new_cmd: str, err: str) -> str:
    """A verify command was wrong and its repair worked: one rule for the Architect, kept across runs and stacks."""
    sys_prompt = (
        "A planner wrote a check command that was wrong. It was repaired and then worked. Write ONE general rule for "
        "writing check commands, in one sentence, so a planner never makes this mistake again. No project names. "
        'Output ONLY JSON: {"lesson": "..."}'
    )
    user = f"Wrong command:\n{old_cmd}\n\nIts error:\n{err[-1200:]}\n\nRepaired command:\n{new_cmd}\n\nReturn ONLY the JSON object."
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}], max_tokens=4096)
    lesson = str(_parse_json_obj(msg.get("content") or "").get("lesson", "")).strip()
    return lesson if fq.add_lesson(PLANNER_LESSONS, lesson) else ""


def learn_lesson(api_url: str, model: str, stack: dict, task: dict, first_err: str) -> str:
    """After a node failed and then passed: one general lesson for this stack, kept across runs."""
    sys_prompt = (
        f"A coding task on a {stack['id']} project failed, then passed. Write ONE general, actionable lesson for any "
        f"future {stack['id']} project, in one sentence, so the same mistake does not happen again. "
        'No project names. Output ONLY JSON: {"lesson": "..."}'
    )
    user = f"Task: {task['title']}\nFirst error:\n{first_err[-1500:]}\n\nReturn ONLY the JSON object."
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}], max_tokens=4096)
    lesson = str(_parse_json_obj(msg.get("content") or "").get("lesson", "")).strip()
    return lesson if fq.add_lesson(stack["id"], lesson) else ""


# =========================
# PHASE 2: RECURSIVE SPLIT
# =========================
def inherit_proof(parent: dict, children: list[dict]):
    """A split or re-plan keeps what the parent had to prove: every child sees the evidence and may edit its files,
    and the last child must pass the same real-program checks."""
    for c in children:
        if parent.get("evidence"):
            c["evidence"] = parent["evidence"]
        if parent.get("must_wire") or parent.get("must_serve"):
            c["files_owned"] = sorted(set(c.get("files_owned") or []) | set(parent.get("files_owned") or []))
    for k in ("must_wire", "must_serve", "must_route", "must_flags", "flag_examples", "must_mkdir", "must_lib", "must_nostub", "raise_above"):
        if parent.get(k) is not None and parent.get(k) != []:
            children[-1][k] = parent[k]


TEST_PATH = re.compile(r"(^|/)tests?(/|_)|_test\.|\.test\.|(^|/)test_[^/]*$|_spec\.")


def mark_skeleton(tasks: list[dict], run_cmd: str):
    """The walking skeleton is done only when the real server listens on $PORT. Without that, a stub server passes
    T1 and every later task builds on a program that never starts."""
    if run_cmd.strip() and tasks:
        tasks[0]["must_serve"] = True


def widen_test_only(children: list[dict]) -> list[str]:
    """A child that owns only test files cannot fix the code its test fails on, so it may edit its siblings' files."""
    widened = []
    for c in children:
        own = c.get("files_owned") or []
        if own and all(TEST_PATH.search(f) for f in own):
            sib = {f for o in children if o is not c for f in (o.get("files_owned") or [])}
            if sib - set(own):
                c["files_owned"] = sorted(set(own) | sib)
                widened.append(c["id"])
    return widened


FAIL_LINE = re.compile(r"error(\[E\d+\])?:|panicked|FAILED|failed|AssertionError|assert|Traceback|not found|refused", re.I)


def fail_line(err: str) -> str:
    """One line a person can read: why the last try failed."""
    lines = [l.strip() for l in (err or "").splitlines() if l.strip()]
    strong = re.compile(r"^(error(\[E\d+\])?:|thread '.*' panicked|FAIL|FAILED|AssertionError|Traceback|\w+Error:|NOT )")
    hit = next((l for l in lines if strong.search(l) and not l.startswith("error: test failed")), "") or \
        next((l for l in lines if FAIL_LINE.search(l) and not l.startswith("error: test failed")), "")
    return (hit or (lines[-1] if lines else ""))[:160]


CHECK_ONLY = re.compile(r"^\s*(?:verify|check|confirm|validate|make sure|test that|run (?:the )?tests?)\b", re.I)


def proof_text(task: dict) -> str:
    parts = []
    if task.get("must_route"):
        parts.append("the server answers " + ", ".join(task["must_route"]))
    if task.get("must_wire"):
        parts.append("the program knows the commands " + ", ".join(task["must_wire"]))
    if task.get("must_flags"):
        parts.append("the program accepts the options " + ", ".join(task["must_flags"]))
    if task.get("must_mkdir") is not None:
        parts.append("the program creates its data dir when it does not exist")
    if task.get("must_lib"):
        parts.append("src/main.rs uses the library crate and declares no module of its own that lib.rs declares")
    if task.get("must_nostub"):
        parts.append("no product code answers 501 Not Implemented")
    if task.get("must_serve"):
        parts.append("the server listens on $PORT")
    if task.get("raise_above") is not None:
        parts.append(f"more than {task['raise_above']} acceptance tests pass")
    return "; ".join(parts)


def merge_check_only(children: list[dict]) -> list[str]:
    """A child that only checks changes nothing, so the proof it inherits as the last child can never pass, while
    the children that change code pass without it. Fold it into the child before: its check joins that verify."""
    dropped, i = [], 1
    while i < len(children):
        c, prev = children[i], children[i - 1]
        if CHECK_ONLY.match(c.get("title") or ""):
            v = (c.get("verify_cmd") or "").strip()
            if v and v != "true" and v != prev.get("verify_cmd"):
                prev["verify_cmd"] = f"{prev.get('verify_cmd') or 'true'} && {v}"
            prev["files_owned"] = sorted(set(prev.get("files_owned") or []) | set(c.get("files_owned") or []))
            for later in children[i + 1:]:
                later["depends_on"] = [prev["id"] if d == c["id"] else d for d in later.get("depends_on") or []]
            dropped.append(c["id"])
            children.pop(i)
        else:
            i += 1
    return dropped


def split_task_recursively(root: pathlib.Path, api_url: str, model: str, task: dict, last_error: str, attempt_diff: str = "") -> list[dict]:
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    sys_prompt = (
        "You are a Divide-and-Conquer Decomposition Specialist. An atomic coding task failed verification "
        "twice. Break it into 2 or 3 MUCH SIMPLER, strictly sequential sub-tasks that isolate the root cause.\n"
        "Output ONLY a JSON array of sub-task objects, each with:\n"
        '  "id", "title", "description", "depends_on", "files_owned", "verify_cmd".\n'
        f'Use IDs "{task["id"]}.1", "{task["id"]}.2", etc. The first child inherits depends_on={task["depends_on"]}; '
        "each subsequent child depends on the previous child. verify_cmd MUST terminate cleanly (never hang).\n"
        "Every sub-task changes code. A sub-task that only verifies, checks or confirms is useless: checking is what "
        "verify_cmd does. The LAST sub-task completes the parent's whole goal."
        + (f"\n{planner_lessons()}" if planner_lessons() else "")
    )
    proof = proof_text(task)
    user_prompt = (
        f"Shared Contract:\n{contract[:4000]}\n\n"
        + (f"The last sub-task passes only when the real program shows this: {proof}. It must edit the files that make it true.\n\n" if proof else "")
        + f"Failed Task:\n{json.dumps(task, indent=2)}\n\n"
        f"Last Verification Error:\n{last_error[:3000]}\n\n"
        f"What the worker wrote before rollback (find the root cause here):\n{attempt_diff[:3000] or '(nothing)'}\n\n"
        f"Tests: {TEST_RULE}\n\n"
        "Return ONLY the JSON array of 2-3 simpler sub-tasks."
    )
    print(f"[forge:split] Subdividing {task['id']} (depth {task['depth']} -> {task['depth']+1})...", flush=True)
    msg, _, usage, dt = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}], max_tokens=4096)
    raw_children = extract_json_block(msg.get("content") or "")
    if isinstance(raw_children, dict):
        raw_children = next((v for v in raw_children.values() if isinstance(v, list)), [])
    if not isinstance(raw_children, list):
        raw_children = []

    children = []
    prev_id = None
    for idx, rc in enumerate(raw_children[:3], start=1):
        cid = rc.get("id") or f"{task['id']}.{idx}"
        deps = list(task.get("depends_on") or []) if idx == 1 else [prev_id]
        children.append({
            "id": cid,
            "title": rc["title"],
            "description": rc["description"],
            "depends_on": deps,
            "files_owned": rc.get("files_owned") or task.get("files_owned") or [],
            "verify_cmd": rc.get("verify_cmd") or task.get("verify_cmd") or "true",
            "depth": task["depth"] + 1,
            "status": "pending",
            "attempts": 0,
            "max_attempts": 3,
        })
        prev_id = cid

    merged = merge_check_only(children)
    if merged:
        log_event(root, "split_check_only_merged", {"parent": task["id"], "ids": merged})
    widened = widen_test_only(children)
    if widened:
        log_event(root, "split_test_only_widened", {"parent": task["id"], "ids": widened})
    log_event(root, "task_split", {"parent": task["id"], "children": [c["id"] for c in children], "dt_s": dt})
    append_progress(root, f"Split `{task['id']}` into `{', '.join(c['id'] for c in children)}` after failure.")
    if children:
        inherit_proof(task, children)
    return children


# =========================
# PHASE 3: RALPH WORKER
# =========================
def execute_worker_node(root: pathlib.Path, api_url: str, model: str, task: dict, prior_error: str = "", dep_context: str = "",
                        lessons: str = "") -> tuple[bool, str]:
    """Run a single atomic task in a FRESH context window (Ralph Loop), then run verify_cmd."""
    if knob("STACK_VERIFY", "0") and not task.get("build_fix"):
        # the project's own build and tests check the task: planner-written checks often test nothing
        task["verify_cmd"] = build_cmd(root, resolve_stack(root)) or task.get("verify_cmd") or ""
    task["verify_cmd"] = localize_cmd(task.get("verify_cmd") or "", root)
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    files = list_project_files(root)

    # Preload any existing owned files (bounded) to save tool turns
    existing_snippets = []
    for rel in task.get("files_owned") or []:
        p = root / rel
        if p.exists() and p.is_file():
            existing_snippets.append(f"--- EXISTING {rel} ---\n{p.read_text(encoding='utf-8', errors='ignore')[:4000]}")

    sys_prompt = (
        "You are an autonomous local coding worker operating in a fresh-context Ralph Loop.\n"
        "Implement ONLY the assigned atomic task cleanly, following CONTRACT.md strictly.\n"
        + ("Use edit_file to change files that exist and write_file only for new files; run_bash to test. "
           "Both only accept the Files Owned. " if knob("EDIT", "0") else
           "Use write_file to create/update files and run_bash to test them. write_file only accepts the Files Owned. ") +
        "Use the real exports shown under Dependency Code; never guess names. "
        "After each edit the forge runs the verify command and shows you its result. Stop once it passes."
        + (f"\n{lessons}" if lessons else "")
        + ("\n/no_think" if knob("NOTHINK", "0") else "")
    )
    user_parts = [
        f"## Assigned Task [{task['id']}]: {task['title']}\n{task['description']}",
        *([f"## Measured on the real program (trust this over the description above)\n{task['evidence'][:3000]}"]
          if task.get("evidence") else []),
        f"## Files Owned\n{', '.join(task.get('files_owned') or [])}",
        f"## Required Verification Command\n`{task['verify_cmd']}`",
        f"## Shared Contract (.forge/CONTRACT.md)\n{contract[:5000]}",
        f"## Current Project Files\n" + ("\n".join(files[:60]) or "(empty)"),
    ]
    rb = router_block(root) if claimed_routes(task) else None
    if rb:
        task["files_owned"] = sorted(set(task.get("files_owned") or []) | {rb[0]})
        user_parts.append(f"## Where Routes Are Registered\nThe router is in {rb[0]} at line {rb[1]}:\n```\n{rb[2]}\n```\n"
                          f"Add each new `.route(...)` to this chain in {rb[0]} and keep every route that is there. "
                          "Do not build a second router in another file, even when the task text names one.")
    if existing_snippets:
        user_parts.append("## Existing Owned Files\n" + "\n\n".join(existing_snippets))
    if dep_context:
        user_parts.append("## Dependency Code (read-only, written by earlier tasks)\n" + dep_context)
    if proof_text(task):
        user_parts.append("## What The Real Program Must Do\nThis task passes only when " + proof_text(task)
                          + ". The forge checks this on the real program, so a test alone cannot make it pass.")
    if prior_error:
        user_parts.append(f"## Previous Attempt Failed — Fix This Exact Error\n```\n{prior_error[:3000]}\n```")
        if task.get("investigation"):
            user_parts.append("## Investigation Of That Error\n" + task["investigation"])
            prod = [f for f in investigation_files(task) if not TEST_PATH.search(f)]
            if prod:
                user_parts.append("## Where To Fix\nThe investigation found the cause in product code: " + ", ".join(prod)
                                  + ". Fix it there. The test describes the right behavior: never change a test to work around a product bug.")
        if error_hints(prior_error):
            user_parts.append("## Known Fix For This Error\n" + error_hints(prior_error))

    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]
    owned = {str(pathlib.PurePosixPath(f)) for f in (task.get("files_owned") or [])}
    WANTED[id(owned)] = set()

    written: set[str] = set()
    cause_lines = list(task.get("investigation_targets") or [])
    for turn in range(1, 9):
        if knob("TRIM", "0") and turn > 1:
            trim_history(messages)
        msg, finish, usage, dt = call_llm(api_url, model, messages, tools=worker_tools(), max_tokens=8192)
        tcs = msg.get("tool_calls") or []
        content = msg.get("content") or ""
        print(
            f"  [worker:{task['id']}] turn={turn} dt={dt}s tcs={len(tcs)} "
            f"in={usage.get('prompt_tokens',0)} out={usage.get('completion_tokens',0)} "
            f"think={(usage.get('completion_tokens_details') or {}).get('reasoning_tokens', 0)}",
            flush=True,
        )
        if content.strip():
            print(f"  [worker:{task['id']}] says: {' '.join(content.split())[:240]}", flush=True)
        asst = {"role": "assistant", "content": content if content else None}
        if tcs:
            asst["tool_calls"] = tcs
        messages.append(asst)
        if not tcs:
            break
        wrote = False
        for tc in tcs:
            fn = tc["function"]
            try:
                args = json.loads(fn.get("arguments", "{}")) if isinstance(fn.get("arguments"), str) else fn.get("arguments", {})
            except Exception as e:
                res = f"ERROR parsing JSON args: {e}"
            else:
                res = exec_tool(root, fn["name"], args, allowed=owned)
                if fn["name"] in ("write_file", "edit_file") and res.startswith("ERROR"):
                    print(f"  [worker:{task['id']}] write refused: {res[:200]}", flush=True)
                if fn["name"] in ("write_file", "edit_file") and res.startswith("Wrote"):
                    if owned and set(owned) - set(task.get("files_owned") or []):
                        task["files_owned"] = sorted(owned)
                        print(f"  [worker:{task['id']}] files_owned widened on request: {args.get('path')}", flush=True)
                    if "WARNING:" in res:
                        print(f"  [worker:{task['id']}] {res.split('WARNING:', 1)[1][:160].strip()}", flush=True)
                    wrote = True
                    written.add(str(pathlib.PurePosixPath(args.get("path", ""))).lstrip("./"))
            messages.append({"role": "tool", "tool_call_id": tc["id"], "name": fn["name"], "content": res})
        if wrote:
            # Run the verify for the worker after each edit turn: it saves a tool turn and stops the loop on success.
            task["verify_cmd"] = localize_cmd(task["verify_cmd"], root)
            vrc, vout, verr = run_sh(task["verify_cmd"], root, timeout=verify_timeout(task["verify_cmd"]))
            vcomb = (vout + "\n" + verr).strip()
            if vrc == 0 and not find_fake_pass(vcomb) and not (not task.get("build_fix") and no_tests_ran(vcomb, task["verify_cmd"])):
                print(f"  [worker:{task['id']}] verify passed after turn {turn}, stopping early", flush=True)
                break
            hidden = hidden_compile_errors(root, vcomb)
            if hidden:
                vcomb += "\n" + hidden
            tail = "\n".join(vcomb.splitlines()[-25:])
            digest = error_digest(vcomb)
            if digest and digest.splitlines()[0].split("  -->")[0] not in tail:
                tail = "Compile errors (from the top of the output):\n" + digest + "\n...\n" + "\n".join(vcomb.splitlines()[-8:])
            note = f"[forge] verify_cmd after your edits: FAIL (exit={vrc})\n```\n{tail}\n```\nFix the cause and write the files again."
            gm = grep_misses(task["verify_cmd"], root)
            if gm:
                note += "\n\n" + gm
            inv = investigate(root, vcomb, limit=2500)
            if not inv["text"]:
                inv = investigate_runtime(root, task, probe=False)
            # Check the cause lines found BEFORE this edit. A fresh investigation names lines that exist by definition.
            left = untouched_targets(root, cause_lines)
            cause_lines = inv["targets"] or cause_lines
            if left:
                note += "\n\n" + target_nudge(left)
                print(f"  [worker:{task['id']}] cause line still unchanged: {left[0]['file']}:{left[0]['line']}", flush=True)
            if inv["text"]:
                note += "\n\n" + inv["text"]
                owned |= set(inv["files"])
            nudge = test_only_nudge(written, sorted(set(inv["files"]) | set(investigation_files(task))))
            if nudge:
                note += "\n\n" + nudge
                print(f"  [worker:{task['id']}] edited only tests while the cause is in product code", flush=True)
            messages.append({"role": "user", "content": note})

    # Deterministic Verification Gate (ground truth)
    task["verify_cmd"] = localize_cmd(task["verify_cmd"], root)
    rc, out, err = run_sh(task["verify_cmd"], root, timeout=verify_timeout(task["verify_cmd"]))
    combined = (out + "\n" + err).strip()
    passed = rc == 0
    fake = (find_fake_pass(combined) or (None if task.get("build_fix") else no_tests_ran(combined, task["verify_cmd"]))) if passed else None
    if fake:
        passed = False
        combined += f"\n[forge] verify exited 0 but shows a check that did not really run: '{fake}'. A pass needs real checks."
    print(f"  [verify:{task['id']}] cmd=`{task['verify_cmd']}` -> {'PASS' if passed else f'FAIL (exit={rc})'}", flush=True)
    if not passed:
        # Surface the real error in the run log so failures can be diagnosed without re-running by hand.
        tail = "\n".join(combined.splitlines()[-6:])
        print(f"  [verify:{task['id']}] last output:\n{tail}", flush=True)
        gm = grep_misses(task["verify_cmd"], root)
        if gm:
            combined += "\n\n" + gm
        hidden = hidden_compile_errors(root, combined)
        if hidden:
            combined += "\n\n" + hidden
    return passed, combined


# =========================
# PHASE 4: CONTINUOUS MILESTONE EXPANSION (15h MODE)
# =========================
def expand_next_milestone(root: pathlib.Path, api_url: str, model: str, milestone_num: int, stack: dict | None = None) -> list[dict]:
    """Inspect completed repo vs SPEC.md and propose the next high-value milestone (or empty if done)."""
    spec = (forge_dir(root) / "SPEC.md").read_text(encoding="utf-8")
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    files = list_project_files(root)
    _, git_log, _ = run_sh("git log --oneline -n 20", root)

    sys_prompt = (
        "You are a Principal Engineer auditing an autonomously built local project during a long-running session.\n"
        "Compare the current workspace against SPEC.md and identify concrete, high-value improvements: "
        "missing features, E2E integration tests, edge-case hardening, UI/UX polish, error handling, or docs.\n"
        "Output ONLY a JSON object:\n"
        '  {"complete": true/false, "rationale": "...", "tasks": [ ... 2 to 5 atomic tasks ... ]}\n'
        "If the app already fulfills 100% of SPEC.md with strong E2E tests and polish, set complete=true and tasks=[].\n"
        f'Use task IDs "M{milestone_num}-T1", "M{milestone_num}-T2", etc. Each task has '
        '"id", "title", "description", "depends_on", "files_owned", "verify_cmd".\n'
        f"Stack rules ({(stack or {}).get('id', 'generic')}): {(stack or STACKS['generic'])['rules']}\nTests: {TEST_RULE}"
    )
    user_prompt = (
        f"## SPEC.md\n{spec[:5000]}\n\n"
        f"## CONTRACT.md\n{contract[:3000]}\n\n"
        f"## Current Files\n" + "\n".join(files) + "\n\n"
        f"## Recent Git Commits\n{git_log}\n\n"
        "Return ONLY the JSON object."
    )
    print(f"[forge:milestone] Auditing repo for Milestone {milestone_num} ({model})...", flush=True)
    sid = (stack or {}).get("id", "generic")
    res, dt, issues = {}, 0.0, []
    for try_n in range(1, 4):
        prompt = user_prompt + ("\n\nYour previous answer had these problems, fix them all:\n- " + "\n- ".join(issues) if issues else "")
        msg, _, _, dt = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}], max_tokens=4096)
        try:
            res = _parse_json_obj(msg.get("content") or "")
        except ValueError:
            issues = ["Return one JSON object with keys complete, rationale, tasks."]
            continue
        issues = validate_plan_tasks([{"id": r.get("id", "?"), "verify_cmd": r.get("verify_cmd", "")} for r in res.get("tasks") or []], sid)
        if not issues:
            break
    if res.get("complete") or not res.get("tasks"):
        log_event(root, "milestone_complete", {"milestone": milestone_num, "rationale": str(res.get("rationale", ""))[:300]})
        append_progress(root, f"Milestone {milestone_num} audit declared project COMPLETE: {res.get('rationale','')}")
        return []

    new_tasks = []
    prev = None
    for i, raw in enumerate(res["tasks"][:5], start=1):
        tid = f"M{milestone_num}-T{i}"
        deps = [d for d in (raw.get("depends_on") or []) if str(d).startswith(f"M{milestone_num}-")] or ([prev] if prev else [])
        prev = tid
        new_tasks.append({
            "id": tid,
            "title": raw["title"],
            "description": raw["description"],
            "depends_on": deps,
            "files_owned": raw.get("files_owned") or [],
            "verify_cmd": raw.get("verify_cmd") or "true",
            "depth": 0,
            "status": "pending",
            "attempts": 0,
            "max_attempts": 3,
        })
    log_event(root, "milestone_expanded", {"milestone": milestone_num, "count": len(new_tasks), "dt_s": dt})
    append_progress(root, f"Milestone {milestone_num} added {len(new_tasks)} tasks: {res.get('rationale','')[:160]}")
    return new_tasks


def unique_ids(new: list[dict], tasks: list[dict]) -> list[dict]:
    """New tasks keep their IDs unless one is taken (a resume restarts the round counters). Then they get a
    suffix, and their own depends_on follows the rename."""
    taken, ren = {t["id"] for t in tasks}, {}
    for t in new:
        tid, k = t["id"], 1
        while tid in taken:
            k += 1
            tid = f"{t['id']}r{k}"
        ren[t["id"]], t["id"] = tid, tid
        taken.add(tid)
    for t in new:
        t["depends_on"] = [ren.get(d, d) for d in t.get("depends_on", [])]
    return new


def fallback_fix_tasks(acceptance_out: str) -> list[dict]:
    """Fix tasks without the model: one per failing acceptance file, with its failing tests and errors.
    Its check is that acceptance file, so the task passes only when those tests do."""
    groups: dict[str, list[str]] = {}
    for line in failing_summary(acceptance_out, limit=20000).splitlines():
        m = re.match(r"^(?:FAIL|ERROR): (\S+) \(([\w.]+)\)", line)
        if m:
            mod = m.group(2).split(".")[0]
            groups.setdefault(mod, []).append(line)
        elif groups and line.startswith("    "):
            groups[list(groups)[-1]].append(line)
    out = []
    for mod, lines in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:3]:
        out.append({"title": f"Make the acceptance tests in acceptance/{mod}.py pass",
                    "description": "Fix the product (never the tests) so these black-box tests pass:\n" + "\n".join(lines)[:2500],
                    "files_owned": [],
                    "verify_cmd": f"python3 -m unittest discover -s acceptance -p {mod}.py -t acceptance"})
    return out


def plan_fix_tasks(root: pathlib.Path, api_url: str, model: str, stack: dict, acceptance_out: str, round_num: int) -> list[dict]:
    """Acceptance failed: the Architect turns the failure into 1 to 3 small fix tasks with real tests."""
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    files = "\n".join(list_project_files(root))
    sys_prompt = (
        "You are the Architect. The finished project failed its acceptance check. Plan the smallest fix.\n"
        "Output ONLY a JSON array of 1 to 3 task objects, each with "
        '"id", "title", "description", "depends_on", "files_owned", "verify_cmd".\n'
        f'Use IDs "F{round_num}-T1", "F{round_num}-T2". Each task depends on the previous one.\n'
        f"Stack rules ({stack['id']}): {stack['rules']}\nTests: {TEST_RULE}\nProduct interface: {SERVER_RULE}\n"
        "Black-box tests in acceptance/ run the product through run_cmd; fix the product so they pass. Tasks never edit acceptance/."
    )
    user_prompt = (
        f"Shared Contract:\n{contract[:3000]}\n\nProject files:\n{files[:2500]}\n\n"
        f"Acceptance output:\n{with_diagnosis(acceptance_out)[:3000]}\n\n"
    )
    faults = product_faults(root, acceptance_out + "\n" + probe_product(root))
    if faults["title"]:
        user_prompt += f"{faults['report']}\n\nThis is the cause. The first task must: {faults['title'][21:]}.\n\n"
    user_prompt += "Return ONLY the JSON array."
    raw, dt = [], 0.0
    for attempt in range(3):   # a reasoning model sometimes answers with nothing usable; ask again
        note = "" if not attempt else "\n\nYour last answer had no usable JSON array. Answer with the JSON array only."
        msg, _, _, d = call_llm(api_url, model, [{"role": "system", "content": sys_prompt},
                                                 {"role": "user", "content": user_prompt + note}], max_tokens=12000)
        dt += d
        raw = extract_json_block(msg.get("content") or "")
        if isinstance(raw, dict):
            raw = next((v for v in raw.values() if isinstance(v, list)), [])
        raw = [r for r in (raw or []) if isinstance(r, dict) and r.get("title")]
        if raw:
            break
    if not raw:
        raw = fallback_fix_tasks(acceptance_out)
        if raw:
            print(f"[forge] the Architect planned no fix, using {len(raw)} task(s) built from the failing tests", flush=True)
    fixes, prev = [], None
    for i, r in enumerate((raw or [])[:3], start=1):
        tid = f"F{round_num}-T{i}"
        fixes.append({
            "id": tid, "title": r.get("title", f"Fix {i}"), "description": r.get("description", ""),
            "depends_on": [prev] if prev else [], "files_owned": r.get("files_owned") or [],
            "verify_cmd": r.get("verify_cmd") or "true", "depth": 0, "status": "pending",
            "attempts": 0, "max_attempts": 3,
        })
        prev = tid
    if faults["title"]:
        if not fixes:
            fixes.append({"id": f"F{round_num}-T1", "title": faults["title"], "description": "", "depends_on": [],
                          "files_owned": faults["files"], "verify_cmd": "true",
                          "depth": 0, "status": "pending", "attempts": 0, "max_attempts": 3})
        apply_faults(fixes[0], faults)
    log_event(root, "fix_planned", {"round": round_num, "count": len(fixes), "dt_s": dt})
    append_progress(root, f"Acceptance fix round {round_num}: {len(fixes)} task(s) planned.")
    return fixes


STALL_WINDOW = 4        # tasks done in a row with no acceptance gain before forge looks for the cause
MAX_INTEGRATION_CHECKS = 3


def acceptance_stalled(hist: list[int], total: int, last_check: int, window: int = STALL_WINDOW) -> bool:
    """hist: acceptance passes after each finished task. True when the last `window` tasks added nothing,
    the product is not done, and the previous check was at least `window` tasks ago."""
    if total <= 0 or len(hist) < window or len(hist) - last_check < window:
        return False
    recent = hist[-window:]
    return max(recent) <= recent[0] and recent[-1] < total


PLAN_ID = re.compile(r"T\d+(?:\.\d+)*")


def plan_reached(tasks: list[dict]) -> float:
    """Share of the planned feature tasks (T1, T2, ...) that were worked on. Fix rounds (I, B) do not count."""
    top = [t for t in tasks if re.fullmatch(r"T\d+", t["id"])]
    return sum(t["status"] in ("done", "split", "blocked") for t in top) / len(top) if top else 1.0


def stall_matters(hist: list[int], tasks: list[dict]) -> bool:
    """0 passing while most features are not built yet is the plan working as planned. A fix round then only
    duplicates the pending feature tasks. After the first test passes, or half the plan, a stall is real."""
    return max(hist or [0]) > 0 or plan_reached(tasks) >= 0.5


def drop_stale_rounds(tasks: list[dict], n: int) -> list[str]:
    """Pending tasks of earlier fix rounds were planned against code that changed since. The new round replaces them."""
    stale = [t["id"] for t in tasks if t["status"] == "pending" and re.match(r"I\d+-", t["id"])
             and not t["id"].startswith(f"I{n}-")]
    if stale:
        tasks[:] = [t for t in tasks if t["id"] not in stale]
        for t in tasks:
            t["depends_on"] = [d for d in (t.get("depends_on") or []) if d not in stale]
    return stale


def failing_summary(out: str, limit: int = 3500) -> str:
    """The failing test names and the first line of each error, so the Architect sees the pattern."""
    lines, keep = (out or "").splitlines(), []
    for i, l in enumerate(lines):
        if l.startswith(("FAIL:", "ERROR:")):
            err = next((x for x in lines[i + 1:i + 30] if re.match(r"^\w*(Error|Exception)\b|^AssertionError", x)), "")
            keep.append(f"{l}\n    {err}")
    return ("\n".join(keep) or out[-limit:])[:limit]


def probe_product(root: pathlib.Path, limit: int = 6) -> str:
    """Ground truth for the Architect: run the real product the way the acceptance tests do and show what it says."""
    gate, lines = load_gate(root), []
    cli = gate.get("cli_cmd", "")
    if cli:
        prog = os.path.basename(cli.split()[-1]) if cli.split() else ""
        seen, calls = set(), []
        for f in fq.acceptance_files(root):
            for a in re.findall(r"run_cli\(\s*f?[\"']([^\"'{]+)", f.read_text(encoding="utf-8", errors="ignore")):
                a = a.strip()
                if prog and (a == prog or a.startswith(prog + " ")):
                    a = a[len(prog):].strip()
                head = a.split()[0] if a.split() else ""
                if head not in seen:
                    seen.add(head)
                    calls.append(a)
        for a in calls[:limit]:
            d = tempfile.mkdtemp(prefix="forge-probe-")
            rc, out, err = run_sh(f"DATA_DIR={d} DB_PATH={d}/app.db {cli} {a}", root, timeout=90)
            shutil.rmtree(d, ignore_errors=True)
            lines.append(f"$ {cli} {a}\n-> exit {rc}: {quiet((err or '') + chr(10) + (out or ''))[:300]}")
    run = gate.get("run_cmd", "")
    if run:
        miss = check_serves(root, timeout=60)
        lines.append(f"$ {run}\n-> " + (miss or "listens on $PORT (the server starts and answers)"))
    return "\n".join(lines) or "(no run_cmd or cli_cmd)"


UNKNOWN_CMD = re.compile(r"unknown (?:sub)?command:?\s*[\"'`]?([\w-]+)|invalid choice: '([\w-]+)'|No such command:?\s*[\"']?([\w-]+)", re.I)
SRC_EXTS = {".go", ".py", ".js", ".mjs", ".cjs", ".ts", ".rs", ".rb", ".java", ".kt", ".cs", ".php"}
SKIP_DIRS = {"acceptance", ".forge", ".git", "node_modules", "vendor", "target", "dist", "build", "__pycache__", ".venv", "venv"}
MAIN_MARK = re.compile(r"^func main\(|^if __name__ == .__main__.|^(?:async )?fn main\(|static void main\(|^#!/usr/bin/env node", re.M)


def unwired_commands(text: str) -> list[str]:
    """Commands the running program says it does not know."""
    out = []
    for m in UNKNOWN_CMD.finditer(text or ""):
        name = next(g for g in m.groups() if g)
        if name not in out:
            out.append(name)
    return out


UNKNOWN_FLAG = re.compile(r"unexpected argument '(--?[\w-]+)' found|unrecognized arguments?:\s*(--?[\w-]+)|"
                          r"unknown (?:flag|option|shorthand flag):?\s*'?(--?[\w-]+)|flag provided but not defined:\s*(-[\w-]+)|"
                          r"[Nn]o such option:?\s*(--?[\w-]+)|error: unknown option '(--?[\w-]+)'")
CLI_PARSER_MARK = re.compile(r"#\[derive\([^)]*Parser|#\[command|#\[arg\(|ArgumentParser\(|add_argument\(|"
                             r"cobra\.Command|flag\.(?:String|Int|Bool)\(|\.option\(|yargs|commander")


def unknown_flags(text: str) -> list[str]:
    """Options the running program rejects, most frequent first."""
    seen: dict[str, int] = {}
    for m in UNKNOWN_FLAG.finditer(text or ""):
        name = next(g for g in m.groups() if g)
        if name not in ("--help", "-h"):
            seen[name] = seen.get(name, 0) + 1
    return sorted(seen, key=lambda k: -seen[k])


BUILD_NOISE = re.compile(r"\s*(warning|\||-->|=|\d+\s*\||Compiling|Finished|Running|Blocking|\^)")


def quiet(text: str) -> str:
    """Program output without the compiler's warnings, so the real message comes first."""
    return "\n".join(l for l in (text or "").splitlines() if l.strip() and not BUILD_NOISE.match(l))


def call_shape(args: str) -> str:
    """Where the options sit in a call: subcommand words and option names, values dropped."""
    out, skip = [], False
    for tok in args.split():
        if tok.startswith("-"):
            out.append(tok.split("=")[0])
            skip = "=" not in tok
        elif skip:
            skip = False
        elif not out or not out[-1].startswith("-"):
            out.append(tok)
    return " ".join(out)


def flag_examples(text: str, trace: pathlib.Path | None = None, per_flag: int = 4) -> dict[str, list[str]]:
    """For each rejected option, real failing calls with different shapes (option before or after the
    subcommand, other subcommands), from the summary text and the acceptance CLI trace."""
    calls = []
    for line in (text or "").splitlines():
        m = re.search(r"\(e\.g\. args: (.+)\)\s*$", line)
        if m:
            calls.append((line, m.group(1).strip()))
    if trace and trace.exists():
        for line in trace.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            calls.append((rec.get("said", ""), rec.get("args", "")))
    ex: dict[str, list[str]] = {}
    shapes: dict[str, set] = {}
    for said, args in calls:
        for f in unknown_flags(said):
            sh = call_shape(args)
            if sh not in shapes.setdefault(f, set()) and len(ex.get(f, [])) < per_flag:
                shapes[f].add(sh)
                ex.setdefault(f, []).append(args)
    return ex


DATA_DIR_FAIL = re.compile(r"unable to open database file|could not open database|"
                           r"(?:No such file or directory|ENOENT)[^\n]{0,80}(?:\.db|\.sqlite|data)", re.I)


def data_dir_fault(text: str) -> tuple[str, str] | None:
    """(error line, args of the failing call) when the program fails because its data dir does not exist yet."""
    for line in (text or "").splitlines():
        if DATA_DIR_FAIL.search(line):
            m = re.search(r"\(e\.g\. args: (.+)\)\s*$", line)
            return line.strip()[:200], (m.group(1).strip() if m else "")
    return None


def check_mkdir(root: pathlib.Path, args: str, timeout: int = 60) -> str | None:
    """Runs a failing call again with a data dir that does not exist yet. None when the program copes."""
    cli = load_gate(root).get("cli_cmd", "")
    if not cli:
        return None
    base = tempfile.mkdtemp(prefix="forge-mkdir-")
    fresh = f"{base}/not/there/yet"
    call = re.sub(r"--data-dir(?:=|\s+)\S+", f"--data-dir {fresh}", args) if args else ""
    try:
        rc, out, err = run_sh(f"DATA_DIR={fresh} DB_PATH={fresh}/app.db {cli} {call} </dev/null", root, timeout=timeout)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    text = quiet((err or "") + "\n" + (out or ""))
    if DATA_DIR_FAIL.search(text):
        return f"DATA DIR NOT CREATED: `{cli} {call}` with a data dir that does not exist yet says:\n{text[:600]}"
    return None


def flags_report(root: pathlib.Path, flags: list[str]) -> tuple[str, list[str]]:
    """Where the CLI is parsed, and what CONTRACT says about each rejected option."""
    texts = {str(rel): f.read_text(encoding="utf-8", errors="ignore") for f, rel in _source_files(root)}
    parsers = [rel for rel, t in texts.items() if CLI_PARSER_MARK.search(t) and not TEST_PATH.search(rel)]
    entries = [rel for rel, t in texts.items() if MAIN_MARK.search(t)]
    files = sorted(set(parsers[:4]) | set(entries[:1]))
    contract = forge_dir(root) / "CONTRACT.md"
    said = []
    if contract.exists():
        for line in contract.read_text(encoding="utf-8", errors="ignore").splitlines():
            if any(f in line for f in flags):
                said.append(line.strip()[:160])
    report = (f"REJECTED OPTIONS: the tests pass {', '.join(flags)} and the real program answers that the option is "
              "unknown, so every one of those tests fails before it checks anything. Add each option to the CLI parser, "
              "where CONTRACT puts it (a global one such as a data dir must work before and after the subcommand), and use its value.")
    if said:
        report += "\nCONTRACT says:\n" + "\n".join(said[:6])
    if files:
        report += "\nThe CLI is parsed in: " + ", ".join(files)
    return report, files


def check_flags(root: pathlib.Path, flags: list[str], examples: dict | None = None, timeout: int = 60) -> str | None:
    """Runs the real program the way a failing test did, plus --help so nothing is written.
    None when it knows every option, else the evidence."""
    cli = load_gate(root).get("cli_cmd", "")
    if not cli or not flags:
        return None
    for flag in flags:
        d = tempfile.mkdtemp(prefix="forge-flag-")
        got = (examples or {}).get(flag) or [f"{flag} {d}"]
        try:
            for args in ([got] if isinstance(got, str) else got):
                rc, out, err = run_sh(f"{cli} {args} --help </dev/null", root, timeout=timeout)
                text = quiet((err or "") + "\n" + (out or ""))
                if flag in unknown_flags(text):
                    return f"OPTION REJECTED: `{cli} {args} --help` says {flag} is unknown:\n{text.strip()[:600]}"
        finally:
            shutil.rmtree(d, ignore_errors=True)
    return None


def _source_files(root: pathlib.Path):
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root)
        if f.is_file() and f.suffix in SRC_EXTS and not (set(rel.parts[:-1]) & SKIP_DIRS) \
                and not re.search(r"(_test\.go|^test_.*\.py|\.test\.[jt]s|\.spec\.[jt]s)$", f.name):
            yield f, rel


def twin_files(texts: dict) -> list[list[str]]:
    """Pairs of source files with the same name and mostly the same lines: a fix can land in the copy that never runs."""
    by_name: dict[str, list] = {}
    for rel in texts:
        by_name.setdefault(rel.name, []).append(rel)

    def lines(rel):
        return {l.strip() for l in texts[rel].splitlines() if len(l.strip()) > 12}

    def similar(a, b) -> bool:
        la, lb = lines(a), lines(b)
        return bool(la and lb) and len(la & lb) / min(len(la), len(lb)) >= 0.5
    return [[str(a), str(b)] for k, v in by_name.items() if len(v) == 2 and similar(*(a := v[0], b := v[1]))
            and k not in ("__init__.py", "index.js", "index.ts", "mod.rs")]


def wiring_report(root: pathlib.Path, probe: str) -> tuple[str, list[str], list[str]]:
    """For each command the program calls unknown: where the code defines it, and where the program really starts.
    Returns (report, commands that exist in code but are unreachable, files involved)."""
    unknown = unwired_commands(probe)
    if not unknown:
        return "", [], []
    files = list(_source_files(root))
    texts = {rel: f.read_text(encoding="utf-8", errors="ignore") for f, rel in files}
    entries = [rel for rel, t in texts.items() if MAIN_MARK.search(t)]
    lines, defined, involved = [], [], set(map(str, entries))
    for name in unknown:
        hits = [str(rel) for rel, t in texts.items() if re.search(rf"[\"'`]{re.escape(name)}[\"'`]", t)]
        if hits:
            defined.append(name)
            involved.update(hits)
            lines.append(f"- `{name}`: the program says it is unknown, but the code defines it in {', '.join(hits)}. "
                         "That code is never reached from the entry point.")
        else:
            lines.append(f"- `{name}`: the program says it is unknown and no source file defines it yet.")
    # Files that name several commands are dispatchers. More than one means main uses only one of them.
    cli, known = load_gate(root).get("cli_cmd", ""), set()
    for line in (probe or "").splitlines():
        if cli and line.startswith(f"$ {cli} "):
            rest = line[len(cli) + 3:].split()
            if rest and re.match(r"^[a-z][\w-]*$", rest[0]):
                known.add(rest[0])
    names = known | set(unknown)
    need = max(2, (len(names) + 1) // 2)   # a dispatcher names most top-level commands, a subcommand file a few
    dispatchers = [str(rel) for rel, t in texts.items()
                   if sum(1 for n in names if re.search(rf"[\"'`]{re.escape(n)}[\"'`]", t)) >= need]
    if len(dispatchers) > 1:
        involved.update(dispatchers)
        lines.append(f"- Several files dispatch commands: {', '.join(dispatchers)}. Keep ONE dispatcher, the one main calls, "
                     "register every command there, and delete the other.")
    twins = twin_files(texts)
    if twins:
        involved.update(x for v in twins for x in v)
        lines.append("- These files exist twice, so a fix can land in the copy that never runs: "
                     + "; ".join(" and ".join(v) for v in twins) + ". Keep the copy that main uses and delete the other.")
    for rel in entries[:2]:
        lines.append(f"\nEntry point {rel}:\n" + texts[rel][:1500])
    return "WIRING (checked by running the real program):\n" + "\n".join(lines), defined, sorted(involved)


def check_wired(root: pathlib.Path, commands: list[str], timeout: int = 60) -> str | None:
    """Runs the real program with each command. None when every one is known to it, else the evidence."""
    cli = load_gate(root).get("cli_cmd", "")
    if not cli or not commands:
        return None
    for name in commands:
        d = tempfile.mkdtemp(prefix="forge-wired-")
        # The bare command: some programs exit early on --help before they dispatch at all.
        proc = subprocess.Popen(f"{cli} {name} </dev/null", shell=True, cwd=str(root), env={**fq.bin_env(root), "PORT": "0", "DATA_DIR": d, "DB_PATH": f"{d}/app.db"},
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:   # it kept running, so the command exists (a server started)
            os.killpg(proc.pid, 9)
            out, _ = proc.communicate()
        finally:
            shutil.rmtree(d, ignore_errors=True)
        if name in unwired_commands(out):
            return f"NOT WIRED: `{cli} {name}` says the command is unknown:\n{(out or '').strip()[:600]}"
    return None


ROUTE_CLAIM = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+`?(/[A-Za-z0-9_/\-]*)(?![A-Za-z0-9_{:<\[/\-])")
ROUTER_MARK = re.compile(r"Router::new|\.route\(|HandleFunc|\bmux\.Handle|\b(?:app|router)\.(?:get|post|put|patch|delete)\(|@app\.(?:get|post|route)")


def claimed_routes(task: dict) -> list[str]:
    """Routes a task says it adds ("POST /calls"). Paths with parameters are left out: a 404 there can be correct."""
    text = f"{task.get('title', '')}\n{task.get('description', '')}"
    out = []
    for m, p in ROUTE_CLAIM.findall(text):
        r = f"{m} {p.rstrip('/') or '/'}"
        if r not in out:
            out.append(r)
    return out[:12]


def route_duty(task: dict, tasks: list[dict]) -> list[str]:
    """Routes this task must make answer. A route in the title is the task's job. A route only in the description
    is context, unless no other open task names it in its title: then nobody else will build it."""
    title = claimed_routes({"title": task.get("title", "")})
    if title:
        return title
    others = {r for t in tasks if t is not task and t.get("status") in ("pending", "in_progress")
              for r in claimed_routes({"title": t.get("title", "")})}
    return [r for r in claimed_routes(task) if r not in others]


def router_block(root: pathlib.Path, span: int = 24) -> tuple[str, int, str] | None:
    """The file and lines where most routes are registered: the place a new route goes."""
    best = None
    for f, rel in _source_files(root):
        if re.search(r"(^|/)tests?(/|_)|_test\.|\.test\.", str(rel)):
            continue
        lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
        hits = [i for i, l in enumerate(lines) if ROUTER_MARK.search(l)]
        if hits and (best is None or len(hits) > best[0]):
            start = max(0, hits[0] - 2)
            best = (len(hits), str(rel), start + 1, "\n".join(lines[start:min(len(lines), hits[-1] + 4, start + span)]))
    return best[1:] if best else None


def router_files(root: pathlib.Path) -> list[str]:
    """Files that build the router or start the program: where a route gets registered."""
    out = []
    for f, rel in _source_files(root):
        t = f.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"(^|/)tests?(/|_)|_test\.|\.test\.", str(rel)):
            continue
        if ROUTER_MARK.search(t) or MAIN_MARK.search(t):
            out.append(str(rel))
    return out[:6]


def unrouted(root: pathlib.Path, routes: list[str], timeout: int = 90) -> list[str] | None:
    """Starts run_cmd and calls each route. A route the server answers with 404 or 405 is not registered.
    None when the server does not start (check_serves reports that)."""
    run = load_gate(root).get("run_cmd", "")
    if not run or not routes:
        return [] if routes is not None else None
    d = tempfile.mkdtemp(prefix="forge-route-")
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    proc = subprocess.Popen(run, shell=True, cwd=str(root), env={**fq.bin_env(root), "PORT": str(port), "DATA_DIR": d, "DB_PATH": f"{d}/app.db"},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        end = time.time() + timeout
        while True:
            if proc.poll() is not None or time.time() > end:
                return None
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
        miss = []
        for r in routes:
            method, path = r.split(" ", 1)
            data = None if method in ("GET", "DELETE") else b"{}"
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                         headers={"Content-Type": "application/json"} if data else {})
            try:
                urllib.request.urlopen(req, timeout=10).close()
            except urllib.error.HTTPError as e:
                if e.code in (404, 405):
                    miss.append(f"{r} -> {e.code}")
            except OSError:
                pass
        return miss
    finally:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            pass
        shutil.rmtree(d, ignore_errors=True)


def mark_routed(root: pathlib.Path, routes: list[str]):
    """Routes the real server answered. From then on the gate checks they still answer."""
    have = [r for r in load_gate(root).get("routed", "").split("|") if r]
    save_gate_fields(root, routed="|".join(dict.fromkeys(have + list(routes))))


def route_report(miss: list[str], files: list[str]) -> str:
    return (f"NOT ROUTED: the server answers 404 or 405 for {', '.join(miss)}. The handler code may exist, but the "
            f"router that main starts never registers it. Register each route in the router (look in {', '.join(files) or 'main'}). "
            "Building is not proof: the real server must answer these routes.")


def check_serves(root: pathlib.Path, timeout: int = 90) -> str | None:
    """Starts run_cmd the way the tests do. None when it listens on $PORT, else the evidence."""
    run = load_gate(root).get("run_cmd", "")
    if not run:
        return None
    d = tempfile.mkdtemp(prefix="forge-serve-")
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    log = pathlib.Path(d) / "out.log"
    # In env: an inline PORT=... prefix is set after the shell expands $PORT in run_cmd, so $PORT would be empty.
    proc = subprocess.Popen(run, shell=True, cwd=str(root), env={**fq.bin_env(root), "PORT": str(port), "DATA_DIR": d, "DB_PATH": f"{d}/app.db"},
                            stdout=log.open("wb"), stderr=subprocess.STDOUT, start_new_session=True)
    out = lambda: log.read_text(encoding="utf-8", errors="ignore").strip()[-600:]
    msg, end, look = None, time.time() + timeout, time.time() + 5
    try:
        while True:
            if proc.poll() is not None:
                msg = f"NOT SERVING: `{run}` exited {proc.returncode} before it listened on $PORT={port}:\n{out()}"
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
            if time.time() > look:
                look = time.time() + 5
                other = [x for x in fq.listen_ports(proc.pid) if x != port]
                if other:
                    msg = (f"NOT SERVING: `{run}` listens on port {other[0]} while $PORT={port}. "
                           f"It must listen on the port in $PORT:\n{out()}")
                    break
            if time.time() > end:
                msg = f"NOT SERVING: `{run}` did not listen on $PORT={port} within {timeout}s:\n{out()}"
                break
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, 9)
            except OSError:
                pass
            proc.wait()
        shutil.rmtree(d, ignore_errors=True)
    return msg


RS_MOD = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+(\w+)\s*;", re.M)
HTTP501_RX = re.compile(r"NOT_IMPLEMENTED|from_u16\(\s*501\s*\)|status(?:_code)?\s*[=(]\s*501\b|\b501\s*[,)]|HTTPStatus\.NOT_IMPLEMENTED"
                         r"|raise NotImplementedError|todo!\(|unimplemented!\(")


def crate_split(root: pathlib.Path) -> tuple[str, list[str]]:
    """A Rust package with src/main.rs and src/lib.rs where main declares its own `mod x;` for modules lib.rs also
    declares: the binary compiles a second copy of them, and every module only lib.rs declares never runs."""
    main, lib = root / "src" / "main.rs", root / "src" / "lib.rs"
    if not (main.is_file() and lib.is_file()):
        return "", []
    mt, lt = main.read_text(encoding="utf-8", errors="ignore"), lib.read_text(encoding="utf-8", errors="ignore")
    own, shared = set(RS_MOD.findall(mt)), set(RS_MOD.findall(lt))
    dup = sorted(own & shared)
    if not dup:
        return "", []
    m = re.search(r'^\s*name\s*=\s*"([^"]+)"', (root / "Cargo.toml").read_text(encoding="utf-8", errors="ignore")
                  if (root / "Cargo.toml").is_file() else "", re.M)
    crate = (m.group(1) if m else "the_crate").replace("-", "_")
    dead = sorted(shared - own)
    report = (f"SPLIT CRATE: src/main.rs declares its own `mod {'; mod '.join(dup)};`, so the program builds a second copy "
              f"of them and never uses src/lib.rs."
              + (f" These modules exist only in lib.rs, so the running program never reaches them: {', '.join(dead)}." if dead else "")
              + f"\nFix: delete those `mod` lines from src/main.rs and use the library: `use {crate}::{{{', '.join(dup)}}};`. "
              "Then the handlers can call the code in every module.")
    return report, ["src/main.rs", "src/lib.rs"]


def stub_handlers(root: pathlib.Path) -> list[str]:
    """file:line of product code that still answers 501 Not Implemented or raises a not-implemented error."""
    hits = []
    for f, rel in _source_files(root):
        if re.search(r"(^|/)tests?(/|_)|_test\.|\.test\.|(^|/)test_|(^|/)acceptance/", str(rel)):
            continue
        for i, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if HTTP501_RX.search(line) and not line.strip().startswith(("//", "#")):
                hits.append(f"{rel}:{i}: {line.strip()[:120]}")
    return hits[:20]


STUB_TASK_RX = re.compile(r"\bstubs?\b|\b501\b|NOT_IMPLEMENTED|not[ _]implemented", re.I)
VERIFY_ONLY_RX = re.compile(r"^\s*(final\s+|full\s+)?(acceptance\s+)?(verif|check|confirm|audit|review|run\b|validate|regression)", re.I)
WORK_RX = re.compile(r"\b(fix|implement|add|wire|replace|create|write|make|build|refactor|remove|update|change)\b", re.I)


def check_only(root: pathlib.Path, task: dict) -> bool:
    """A task that only runs the tests and confirms they pass. The gate and the acceptance suite already do that
    after every task, so the worker has nothing to build."""
    if task.get("build_fix") or not VERIFY_ONLY_RX.search(task["title"]) or WORK_RX.search(re.split(r"\b(?:after|once|when)\b", task["title"])[0]):
        return False
    keys = [k for k in ENTRY_KEYS + ("must_route",) if task.get(k)]
    return not keys or (keys == ["must_nostub"] and not stub_handlers(root))


def source_changed(root: pathlib.Path) -> bool:
    """True when the working tree has changes outside .forge. Tasks start from a clean tree."""
    _, diff, _ = run_sh("git status --porcelain -- . ':!.forge'", root)
    return bool(diff.strip())


def stub_fault(root: pathlib.Path, evidence: str) -> tuple[str, list[str]]:
    """Acceptance tests get 501 from handlers that are still stubs: report the stub lines."""
    n = sum(int(m.group(1)) for m in re.finditer(r"^(\d+) test\(s\): AssertionError: 501 != ", evidence or "", re.M))
    n = n or len(re.findall(r"^AssertionError: 501 != \d+", evidence or "", re.M))
    if n < 2:
        return "", []
    hits = stub_handlers(root)
    if not hits:
        return "", []
    report = (f"STUB HANDLERS: {n} acceptance test(s) get 501 Not Implemented. These lines still answer it:\n"
              + "\n".join(hits) + "\nReplace each stub with the real work: call the module that does it, store the "
              "data, and answer the status and body CONTRACT gives.")
    return report, sorted({h.split(":", 1)[0] for h in hits})


def product_faults(root: pathlib.Path, evidence: str, skip=()) -> dict:
    """Measured faults of the entry point, found in what the real program printed: commands it does not know
    although the code defines them, and a server that does not listen on $PORT."""
    wiring, unwired, files = wiring_report(root, evidence)
    m = re.search(r"NOT SERVING:[^\n]*(?:\n(?!\$ |-> )[^\n]*){0,6}", evidence or "")
    serving = m.group(0).strip() if m else None
    serve_report = ""
    if serving:
        texts = {rel: f.read_text(encoding="utf-8", errors="ignore") for f, rel in _source_files(root)}
        pm = re.search(r"listens on port (\d+)", serving)
        needle = re.compile(rf"\b{pm.group(1)}\b" if pm else r"\bPORT\b")
        hits = [f"{rel}:{i}: {l.strip()[:120]}" for rel, t in texts.items()
                for i, l in enumerate(t.splitlines(), 1) if needle.search(l)][:12]
        twins = twin_files(texts)
        entries = [rel for rel, t in texts.items() if MAIN_MARK.search(t)]
        serve_report = f"SERVER (checked by starting run_cmd with a PORT):\n{serving}"
        if hits:
            serve_report += (f"\nLines with {'port ' + pm.group(1) if pm else 'PORT'} (fix every one that main reaches):\n"
                             + "\n".join(hits))
        if twins:
            serve_report += ("\nThese files exist twice, so a fix can land in the copy that never runs: "
                             + "; ".join(" and ".join(v) for v in twins) + ". Keep the copy that main uses and delete the other.")
        for rel in entries[:1]:
            serve_report += f"\nEntry point {rel}:\n" + texts[rel][:1200]
        files = sorted(set(files) | {h.split(":", 1)[0] for h in hits} | {x for v in twins for x in v}
                       | {str(e) for e in entries[:1]})
    dd = data_dir_fault(evidence)
    dd_report = ""
    if dd:
        dd_report = (f"MISSING DATA DIR: the program fails when its data dir does not exist yet:\n{dd[0]}\n"
                     "Create the directory and its parents (create_dir_all, os.makedirs, mkdir -p) before opening the "
                     "database, in the one place that opens it.")
        files = sorted(set(files) | set(store_files(root)) | {str(rel) for f, rel in _source_files(root)
                                                              if MAIN_MARK.search(f.read_text(encoding="utf-8", errors="ignore"))})
    flags = unknown_flags(evidence)
    flag_report = ""
    if flags:
        flag_report, ffiles = flags_report(root, flags)
        files = sorted(set(files) | set(ffiles))
    split, sfiles = crate_split(root) if "must_lib" not in skip else ("", [])
    stubs, stfiles = stub_fault(root, evidence) if "must_nostub" not in skip else ("", [])
    if "must_wire" in skip:
        wiring, unwired = "", []
    if "must_serve" in skip:
        serving, serve_report = None, ""
    if "must_flags" in skip:
        flags, flag_report = [], ""
    if "must_mkdir" in skip:
        dd, dd_report = None, ""
    files = sorted(set(files) | set(sfiles) | set(stfiles))
    fixes = ([f"wire {', '.join(unwired)} into the dispatcher that main calls"] if unwired else []) + \
            (["make main.rs use the library crate"] if split else []) + \
            (["replace the stub handlers that answer 501"] if stubs else []) + \
            (["make the server listen on the port in $PORT"] if serving else []) + \
            ([f"accept the option {', '.join(flags)} in the CLI parser"] if flags else []) + \
            (["create the data dir before opening the database"] if dd else [])
    report = "\n\n".join(x for x in (wiring, split, stubs, serve_report, flag_report, dd_report) if x)
    return {"report": report, "unwired": unwired, "serving": serving, "flags": flags, "mkdir": dd[1] if dd else None,
            "split": bool(split), "stubs": bool(stubs),
            "flag_examples": flag_examples(evidence, forge_dir(root) / "cli_trace.jsonl") if flags else {}, "files": files,
            "title": ("Fix the entry point: " + " and ".join(fixes)) if fixes else ""}


def apply_faults(task: dict, faults: dict) -> dict:
    """The task gets the evidence, and it passes only when the real program shows the fault is gone."""
    if faults["unwired"]:
        task["must_wire"] = faults["unwired"]
    if faults["serving"]:
        task["must_serve"] = True
    if faults.get("mkdir") is not None:
        task["must_mkdir"] = faults["mkdir"]
    if faults.get("split"):
        task["must_lib"] = True
    if faults.get("stubs"):
        task["must_nostub"] = True
    if faults.get("flags"):
        task["must_flags"] = faults["flags"]
        task["flag_examples"] = faults.get("flag_examples") or {}
    task["evidence"] = faults["report"][:4000]   # its own field: rewrites and splits never drop it
    # The fix may live in a file the planner did not list: the evidence decides what the task may edit.
    task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(faults["files"]))
    return task


def integration_check(root: pathlib.Path, api_url: str, model: str, stack: dict, state: dict, acc_out: str, n: int) -> str:
    """Tasks keep passing their own tests while the black-box tests stay flat. The Architect finds the cause the
    remaining tasks will not fix (a feature never wired into the entry point, wrong data dir, bad tests) and plans
    a fix now, before the rest is built on top. Returns the cause: product, tests or none."""
    tasks = state["tasks"]
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    done = [t["title"] for t in tasks if t["status"] == "done"][-15:]
    pending = [t["title"] for t in tasks if t["status"] == "pending"]
    probe = probe_product(root)
    faults = product_faults(root, probe + "\n" + acc_out)
    sys_prompt = (
        "You are the Architect. Many tasks passed their own tests, but the black-box acceptance tests did not improve. "
        "Find the cause that the PENDING tasks will not fix. Typical causes: features built but never wired into the "
        "entry point or router, a wrong data dir or port, a missing build step, or acceptance tests that contradict "
        "CONTRACT. If the pending tasks will build what the failing tests need, answer none.\n"
        f"Stack rules ({stack['id']}): {stack['rules']}\nTests: {TEST_RULE}\nProduct interface: {SERVER_RULE}\n"
        'Output ONLY JSON: {"cause": "product" | "tests" | "none", "why": "one line", "tasks": [1 to 3 task objects with '
        '"title", "description", "files_owned", "verify_cmd"]}. tasks only for product. Tasks never edit acceptance/.'
        + (f"\n{planner_lessons()}" if planner_lessons() else "")
    )
    user = (f"Shared Contract:\n{contract[:3000]}\n\nProject files:\n{chr(10).join(list_project_files(root))[:2000]}\n\n"
            f"Done tasks:\n- " + "\n- ".join(done) + "\n\nPending tasks:\n- " + ("\n- ".join(pending) or "(none)")
            + f"\n\nFailing acceptance tests:\n{failing_summary(acc_out)}\n\n"
            f"What the real product says when run like the tests run it (ground truth):\n{probe}\n\n"
            + (f"{faults['report']}\n\nThis is the cause. The first task must: {faults['title'][21:]}.\n\n" if faults["title"] else "")
            + "Return ONLY the JSON object.")
    msg, _, _, _ = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}], max_tokens=12000)
    obj = _parse_json_obj(msg.get("content") or "")
    cause = str(obj.get("cause", "none")).strip().lower()
    why = str(obj.get("why", ""))[:300]
    if faults["title"]:
        # Measured, so it overrides the Architect: the running program shows the entry point is broken.
        cause, why = "product", f"{faults['title']}. {why}"[:300]
        if not [r for r in (obj.get("tasks") or []) if isinstance(r, dict) and r.get("title")]:
            obj["tasks"] = [{"title": faults["title"], "description": "", "files_owned": faults["files"], "verify_cmd": "true"}]
    if cause == "product" and not [r for r in (obj.get("tasks") or []) if isinstance(r, dict) and r.get("title")]:
        # The cause is known but no task came back: a cause with no task changes nothing, so plan one from the cause.
        entry = [str(rel) for f, rel in _source_files(root) if MAIN_MARK.search(f.read_text(encoding="utf-8", errors="ignore"))][:1]
        obj["tasks"] = [{"title": f"Fix the cause the acceptance tests show: {why[:120]}",
                         "description": f"The Architect found why the acceptance tests stay flat: {why}\n"
                                        f"Fix exactly that in the product, then run the program like the tests do.\n\n{probe[:1500]}",
                         "files_owned": entry, "verify_cmd": "true"}]
        log_event(root, "integration_fallback_task", {"n": n, "why": why[:160]})
    log_event(root, "integration_check", {"n": n, "cause": cause, "why": why})
    append_progress(root, f"Integration check {n}: acceptance stopped improving. Cause: {cause}. {why}")
    print(f"[forge] integration check {n}: cause={cause} {why}", flush=True)
    if cause == "tests":
        review_acceptance_tests(root, api_url, model, acc_out)
    elif cause == "product":
        new, prev = [], None
        for i, r in enumerate([r for r in (obj.get("tasks") or []) if isinstance(r, dict) and r.get("title")][:3], start=1):
            tid = f"I{n}-T{i}"
            new.append({"id": tid, "title": r["title"], "description": r.get("description", ""),
                        "depends_on": [prev] if prev else [], "files_owned": r.get("files_owned") or [],
                        "verify_cmd": localize_cmd(r.get("verify_cmd") or "true", root), "depth": 0, "status": "pending",
                        "attempts": 0, "max_attempts": 3})
            prev = tid
        if new and faults["title"]:
            apply_faults(new[0], faults)
        if new:
            stale = drop_stale_rounds(tasks, n)
            if stale:
                log_event(root, "stale_tasks_dropped", {"n": n, "ids": stale})
            # Run them next: everything still pending is built on top of a working entry point.
            at = next((i for i, t in enumerate(tasks) if t["status"] == "pending"), len(tasks))
            new[-1]["raise_above"] = ar_last_passed(state)
            tasks[at:at] = unique_ids(new, tasks)
            log_event(root, "integration_tasks", {"n": n, "ids": [t["id"] for t in new]})
    return cause


# =========================
# MAIN RUN LOOP
# =========================
def acquire_lock(root: pathlib.Path):
    """Acquire an exclusive non-blocking lockfile so two forge processes never race on tasks.json."""
    lock_path = forge_dir(root) / "forge.lock"
    f = lock_path.open("w", encoding="utf-8")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        print(f"[forge] Another local-forge instance is already running on {root}. Exiting.", flush=True)
        raise SystemExit(EXIT_LOCKED)
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


TASK_CAP_MIN_H, TASK_CAP_MAX_H = 0.75, 1.5


_WALL0 = time.time() - time.monotonic()


def awake() -> float:
    """Wall-clock time minus the time the machine slept. time.monotonic() stops while the Mac sleeps, so budgets,
    task caps and stall timers built on this clock only count the hours the machine was really working."""
    return time.monotonic() + _WALL0


def slept_s() -> float:
    """Seconds this process spent with the machine asleep."""
    return max(0.0, time.time() - awake())


def task_cap_s(run_hours: float) -> float:
    """Most time one task may take before it is split: 15% of the run, between 45 and 90 minutes."""
    return 3600 * min(TASK_CAP_MAX_H, max(TASK_CAP_MIN_H, 0.15 * run_hours))


def run_loop(root: pathlib.Path, api_url: str, architect_model: str, worker_model: str, max_hours: float, max_depth: int, continuous: bool, unblock: bool = False, stack_override: str | None = None,
             architect_api_url: str | None = None, max_fix_rounds: int = 2, max_milestones: int = 8, replan: bool = False):
    ensure_git(root)
    stack = resolve_stack(root, override=stack_override)
    arch_url = architect_api_url or api_url
    lock_handle = acquire_lock(root)
    try:
        if fq.acceptance_files(root) and not load_gate(root).get("run_cmd"):
            try:
                ensure_run_cmd(root, arch_url, architect_model)
            except Exception as e:
                print(f"[forge] run_cmd check failed: {e}", flush=True)
        if replan:
            # Every retry failed on the blocked nodes: the Architect plans a new approach for each one.
            state = load_tasks(root)
            replanned = replan_blocked(root, arch_url, architect_model, state.get("tasks", []))
            if replanned:
                save_tasks(root, state)
                log_event(root, "replanned", {"ids": replanned})
                append_progress(root, f"Re-planned blocked nodes with a new approach: {', '.join(replanned)}")
                print(f"[forge] Re-planned blocked nodes: {', '.join(replanned)}", flush=True)
        # Crash recovery: reset any stale in_progress nodes (and optionally blocked nodes)
        state = load_tasks(root)
        recovered = []
        was_in_progress = False
        for t in state.get("tasks", []):
            if t.get("status") == "in_progress":
                t["status"] = "pending"
                recovered.append(t["id"])
                was_in_progress = True
            elif unblock and t.get("status") == "blocked":
                t["status"] = "pending"
                t["attempts"] = 0
                t["verify_repaired"] = False
                t["rewritten"] = False
                t.pop("last_error", None)
                recovered.append(f"{t['id']}(unblocked)")
        if recovered:
            # A node that was in_progress when the process died may have left partial edits. Drop them.
            if was_in_progress:
                git_rollback_working_tree(root)
            save_tasks(root, state)
            append_progress(root, f"Startup recovery reset nodes to pending: {', '.join(recovered)}")
            print(f"[forge] Recovered nodes to pending: {', '.join(recovered)}", flush=True)

        cycles = break_dependency_cycles(state.get("tasks", []))
        if cycles:
            save_tasks(root, state)
            log_event(root, "dependency_cycle_broken", {"edges": cycles})
            print(f"[forge] Broke dependency cycles: {', '.join(cycles)}", flush=True)
        worker_model, api_url = pick_worker(root, api_url, worker_model, architect_model, arch_url)
        reap_strays(root)
        untracked = ensure_ignores(root, stack["id"])
        if untracked:
            log_event(root, "build_output_untracked", {"dirs": untracked})
            print(f"[forge] stopped tracking build output: {', '.join(untracked)}", flush=True)
        if tree_dirty(root) or run_sh("git ls-files -u | head -1", root)[1].strip():
            git_rollback_working_tree(root)
            log_event(root, "tree_cleaned", {"id": "startup"})
            print("[forge] the tree had uncommitted edits from an earlier run; reset to the last commit", flush=True)
        state = load_tasks(root)
        if not ensure_green_build(root, stack, state):
            ensure_entry_point(root, stack, state)
        audit_routes(root, state)
        save_tasks(root, state)

        deadline = awake() + max_hours * 3600.0
        t_start = time.time()
        exit_code = EXIT_BUDGET  # stays when the loop ends because the time budget ran out

        while awake() < deadline:
            state = load_tasks(root)
            tasks = state["tasks"]
            task = next_ready_task(tasks)

            if task is None:
                pending_left = [t for t in tasks if t["status"] == "pending"]
                if pending_left:
                    print(f"[forge] {len(pending_left)} tasks blocked by failed dependencies. Stopping.", flush=True)
                    exit_code = EXIT_BLOCKED
                    break
                if any(t["status"] == "blocked" for t in tasks):
                    print("[forge] DAG finished with blocked tasks. Skipping acceptance.", flush=True)
                    exit_code = EXIT_BLOCKED
                    break
                acc_ok, acc_out = run_gate(root, stack, include_smoke=True)
                if acc_ok and fq.acceptance_files(root):
                    ar = fq.run_acceptance(root)
                    note_restored(root, ar)
                    log_event(root, "acceptance_progress", {"id": "final", "passed": ar["passed"], "total": ar["total"]})
                    if not ar["ok"]:
                        acc_ok = False
                        acc_out = f"ACCEPTANCE TESTS {ar['passed']}/{ar['total']} passed (black-box, acceptance/):\n{ar['out'][-2500:]}"
                fix_round = state.get("fix_round", 0)
                log_event(root, "acceptance", {"ok": acc_ok, "stack": stack["id"], "round": fix_round})
                append_progress(root, f"ACCEPTANCE {'PASS' if acc_ok else 'FAIL'} ({stack['id']}, round {fix_round})"
                                + ("" if acc_ok else f": {acc_out[:300]}"))
                print(f"[forge] Acceptance ({stack['id']}, round {fix_round}): {'PASS' if acc_ok else 'FAIL'}", flush=True)
                if acc_ok:
                    # Accepted. In continuous mode the audit plans the next milestone on top of a green project.
                    if continuous and awake() + 600 < deadline and state.get("milestone", 1) < max_milestones:
                        next_m = state.get("milestone", 1) + 1
                        try:
                            more = expand_next_milestone(root, arch_url, architect_model, next_m, stack)
                        except Exception as e:
                            print(f"[forge] milestone planning failed: {e}", flush=True)
                            more = []
                        if more:
                            state["milestone"] = next_m
                            state["fix_round"] = 0
                            state["tasks"].extend(more)
                            save_tasks(root, state)
                            continue
                    print("[forge] All DAG tasks completed and accepted!", flush=True)
                    exit_code = EXIT_DONE
                    break
                print(acc_out, flush=True)
                if fix_round >= max_fix_rounds or awake() + 300 > deadline:
                    print("[forge] Acceptance failed and no fix rounds are left.", flush=True)
                    exit_code = EXIT_ACCEPT_FAIL
                    break
                if fix_round >= 1 and acc_out.startswith("ACCEPTANCE TESTS"):
                    # Tests can be wrong too. QA checks them against CONTRACT once per round before more fixes.
                    try:
                        review_acceptance_tests(root, arch_url, architect_model, acc_out)
                    except Exception as e:
                        print(f"[forge] acceptance test review failed: {e}", flush=True)
                try:
                    fixes = plan_fix_tasks(root, arch_url, architect_model, stack, acc_out, fix_round + 1)
                except Exception as e:
                    print(f"[forge] fix planning failed: {e}", flush=True)
                    exit_code = EXIT_ACCEPT_FAIL
                    break
                if not fixes:
                    exit_code = EXIT_ACCEPT_FAIL
                    break
                state["fix_round"] = fix_round + 1
                fixes[-1]["raise_above"] = ar_last_passed(state)
                state["tasks"].extend(unique_ids(fixes, state["tasks"]))
                save_tasks(root, state)
                continue

            if check_only(root, task):
                gate_ok, _ = run_gate(root, stack)
                task["status"], task["check_only"] = "done", True
                log_event(root, "check_only_closed", {"id": task["id"], "gate_ok": gate_ok})
                append_progress(root, f"Closed `{task['id']}` without a worker: it only re-runs checks that run after every task.")
                print(f"[forge] {task['id']} only re-runs the tests; the gate and acceptance do that after every task. Closed.", flush=True)
                save_tasks(root, state)
                continue
            print(f"\n[forge] >>> Starting {task['id']} (depth={task['depth']}): {task['title']}", flush=True)
            # Pre-flight: a verify_cmd that fails the static checks gets repaired before any worker turn is spent.
            issues = validate_plan_tasks([task], stack["id"], root)
            if issues and not task.get("verify_repaired"):
                try:
                    task["verify_cmd"] = repair_verify(root, arch_url, architect_model, task, "; ".join(issues))
                    task["verify_repaired"] = True
                    log_event(root, "verify_repaired", {"id": task["id"], "reason": "preflight"})
                    append_progress(root, f"Pre-flight repaired verify_cmd of `{task['id']}`: {'; '.join(issues)[:200]}")
                except Exception as e:
                    print(f"[forge] pre-flight verify repair failed for {task['id']}: {e}", flush=True)
            # Proactive split: a task the Architect rated very hard is split before any attempt is spent on it.
            if task.get("complexity", 0) >= 8 and task["depth"] < max_depth and task["attempts"] == 0 and not task.get("presplit"):
                task["presplit"] = True
                try:
                    children = split_task_recursively(root, arch_url, architect_model, task,
                                                      f"PROACTIVE SPLIT: the Architect rated this task {task['complexity']}/10 before any attempt. "
                                                      "Split it into 2 or 3 smaller, sequential steps a small model can finish alone.")
                except Exception as e:
                    print(f"[forge] proactive split failed for {task['id']}: {e}", flush=True)
                    children = []
                if children:
                    task["status"] = "split"
                    idx = tasks.index(task)
                    tasks[idx + 1 : idx + 1] = children
                    rewire_dependencies(tasks, task["id"], children[-1]["id"])
                    save_tasks(root, state)
                    continue
            task["status"] = "in_progress"
            save_tasks(root, state)
            log_event(root, "task_started", {"id": task["id"], "depth": task["depth"], "title": task["title"][:120]})

            passed, last_err, first_err = False, "", ""
            task_ar = None
            prev_ev = None
            if tree_dirty(root):  # every task starts from the last green commit
                git_rollback_working_tree(root)
                log_event(root, "tree_cleaned", {"id": task["id"]})
            lessons = fq.lessons_block(stack["id"])
            stubs0 = len(stub_handlers(root))  # a task about stubs must leave fewer of them
            last_err = apply_carry(root, task, stack["id"])
            cap_s = task_cap_s(max_hours)
            while task["attempts"] < task.get("max_attempts", 3) and awake() < deadline and task.get("spent_s", 0) < cap_s:
                task["attempts"] += 1
                save_tasks(root, state)
                t_try = awake()
                passed, last_err = execute_worker_node(root, api_url, worker_model, task, prior_error=last_err,
                                                       dep_context=dependency_context(root, tasks, task), lessons=lessons)
                slow = SPEED.pop("pending", None)
                if slow:
                    log_event(root, "slow_llm", slow)
                    append_progress(root, f"The model is slow ({slow['tok_s']} tok/s). Busy programs: {'; '.join(slow['busy']) or 'none'}")
                task["spent_s"] = round(task.get("spent_s", 0) + awake() - t_try)
                if passed and task.get("must_mkdir") is not None:
                    miss = check_mkdir(root, task["must_mkdir"])
                    if miss:
                        task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(store_files(root)))
                        passed, last_err = False, miss
                        print(f"[forge] {task['id']} passed its verify but the program still needs its data dir to exist.", flush=True)
                if passed and task.get("must_lib"):
                    rep, _ = crate_split(root)
                    if rep:
                        passed, last_err = False, rep
                        print(f"[forge] {task['id']} passed its verify but main.rs still builds its own copy of the modules.", flush=True)
                if passed and task.get("must_nostub"):
                    left = stub_handlers(root)
                    if left:
                        task["files_owned"] = sorted(set(task.get("files_owned") or []) | {h.split(":", 1)[0] for h in left})
                        passed, last_err = False, "STUB HANDLERS LEFT: these lines still answer 501 Not Implemented:\n" + "\n".join(left)
                        print(f"[forge] {task['id']} passed its verify but {len(left)} stub handler(s) still answer 501.", flush=True)
                if passed and stubs0 and not task.get("build_fix") and STUB_TASK_RX.search(f"{task['title']} {task.get('description', '')}"):
                    left = stub_handlers(root)
                    if len(left) >= stubs0:
                        task["files_owned"] = sorted(set(task.get("files_owned") or []) | {h.split(":", 1)[0] for h in left})
                        passed, last_err = False, ("STUBS NOT REPLACED: this task is about stub handlers, but the same "
                                                   f"{len(left)} line(s) still answer 501 Not Implemented:\n" + "\n".join(left)
                                                   + "\nReplace the stubs this task names with the real work.")
                        log_event(root, "stubs_unchanged", {"id": task["id"], "left": len(left)})
                        print(f"[forge] {task['id']} passed its verify but left all {len(left)} stub handler(s) in place.", flush=True)
                if passed and not task.get("build_fix") and not VERIFY_ONLY_RX.search(task["title"]) and not source_changed(root):
                    # A pass with no code change proves only that the verify does not test the task. Ask once more,
                    # then accept: the work may really be done already.
                    task["noop_strikes"] = task.get("noop_strikes", 0) + 1
                    if task["noop_strikes"] < 2:
                        passed, last_err = False, ("NO CODE CHANGED: the verify passed, but you did not change any file. "
                                                   f"The task asks for this work: {task['title']}\nMake the change in the "
                                                   "Files Owned. If it is already done, say where, and change nothing.")
                        log_event(root, "noop_rejected", {"id": task["id"]})
                        print(f"[forge] {task['id']} passed its verify without changing any code.", flush=True)
                    else:
                        log_event(root, "noop_accepted", {"id": task["id"]})
                if passed and task.get("must_flags"):
                    miss = check_flags(root, task["must_flags"], task.get("flag_examples"))
                    if miss:
                        rep, ffiles = flags_report(root, task["must_flags"])
                        task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(ffiles))
                        passed, last_err = False, f"{miss}\n\n{rep}"
                        print(f"[forge] {task['id']} passed its verify but the program still rejects {', '.join(task['must_flags'])}.", flush=True)
                if passed and task.get("must_wire"):
                    # Compiling is not proof of wiring: the real program must know every command.
                    miss = check_wired(root, task["must_wire"])
                    if miss:
                        fresh = product_faults(root, miss)
                        task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(fresh["files"]))
                        task["evidence"] = fresh["report"][:4000]
                        passed, last_err = False, f"{miss}\n\n{fresh['report']}"
                        print(f"[forge] {task['id']} passed its verify but a command is still not wired.", flush=True)
                    else:
                        keep = sorted(set(load_gate(root).get("wired", "").split()) | set(task["must_wire"]))
                        save_gate_fields(root, wired=" ".join(keep))
                if passed and task.get("must_serve"):
                    miss = check_serves(root)
                    if miss:
                        fresh = product_faults(root, miss)
                        task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(fresh["files"]))
                        task["evidence"] = fresh["report"][:4000]
                        passed, last_err = False, f"{miss}\n\n{fresh['report']}"
                        print(f"[forge] {task['id']} passed its verify but the server does not listen on $PORT.", flush=True)
                    else:
                        save_gate_fields(root, serves="yes")
                # A build fix only has to build: the routes its text names belong to the tasks that add them.
                routes = task.get("must_route") or ([] if task.get("build_fix") else route_duty(task, state["tasks"]))
                if passed and routes and load_gate(root).get("run_cmd"):
                    miss = unrouted(root, routes)
                    if miss is not None and not miss:
                        mark_routed(root, routes)
                    if miss:
                        files = router_files(root)
                        task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(files))
                        passed, last_err = False, route_report(miss, files)
                        log_event(root, "not_routed", {"id": task["id"], "routes": miss[:8]})
                        print(f"[forge] {task['id']} passed its verify but the server does not answer {', '.join(miss)}.", flush=True)
                if passed:
                    # The node passed its own verify. The project gate checks that it did not break the rest.
                    gate_ok, gate_out = run_gate(root, stack)
                    if not gate_ok:
                        passed, last_err = False, f"PROJECT GATE FAILED ({stack['id']}):\n{gate_out}"
                        if gate_out.startswith("NOT COMPILED"):
                            # Declaring a module means editing its parent: let the task own those files.
                            parents = {p for p in ("src/main.rs", "src/lib.rs") if (root / p).exists()}
                            parents |= {str(pathlib.Path(o).parent / "mod.rs") for o in rust_orphans(root)
                                        if pathlib.Path(o).parent.name != "src"}
                            task["files_owned"] = sorted(set(task.get("files_owned") or []) | parents)
                        if gate_out.startswith("IN-MEMORY STORE"):
                            task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(store_files(root)))
                        key = [l.strip() for l in gate_out.splitlines()
                               if re.search(r"error|FAILED|panicked|failed|\bfail\b", l)][:4]
                        log_event(root, "gate_failed", {"id": task["id"], "stack": stack["id"], "why": key[:2]})
                        print(f"[forge] {task['id']} passed its verify but the project gate failed:\n  " + "\n  ".join(key), flush=True)
                task_ar = None
                if passed and fq.acceptance_files(root):
                    task_ar, acc_err = acceptance_verdict(root, task, state)
                    if acc_err:
                        passed, last_err = False, acc_err
                        log_event(root, "acceptance_rejected", {"id": task["id"], "passed": task_ar["passed"], "why": acc_err[:120]})
                        print(f"[forge] {task['id']} passed its verify but {acc_err.split(':')[0].lower()}.", flush=True)
                if passed:
                    break
                first_err = first_err or last_err
                cur_ev = (error_signature(last_err), code_fingerprint(root))
                kind = evidence_kind(last_err, prev_ev, cur_ev)
                if kind == "stuck" and not same_error_without_code(root, task["verify_cmd"], cur_ev[0]):
                    kind = match_failure(last_err)
                prev_ev = cur_ev
                if kind is None:
                    # No pattern knows this error: ask the Architect once per distinct error.
                    cache = task.setdefault("diag_cache", {})
                    if cur_ev[0] not in cache:
                        try:
                            cache[cur_ev[0]] = classify_failure(arch_url, architect_model, task, last_err)
                        except Exception as e:
                            print(f"[forge] classify failed for {task['id']}: {e}", flush=True)
                            cache[cur_ev[0]] = "logic"
                    kind = cache[cur_ev[0]]
                task["last_diagnosis"] = kind
                inv = investigate(root, last_err)
                if not inv["text"]:
                    inv = investigate_runtime(root, task)
                if inv["text"]:
                    task["investigation"] = inv["text"]
                    task["investigation_targets"] = inv["targets"]
                    task["investigation_files"] = inv["files"]
                    extra = sorted(set(inv["files"]) - set(task.get("files_owned") or []))
                    task["files_owned"] = sorted(set(task.get("files_owned") or []) | set(inv["files"]))
                    log_event(root, "investigated", {"id": task["id"], "files": inv["files"], "widened": extra,
                                                     "lead": inv["text"].split("\n\n")[1][:160] if "\n\n" in inv["text"] else ""})
                else:
                    task.pop("investigation", None)
                    task.pop("investigation_targets", None)
                log_event(root, "task_diagnosed", {"id": task["id"], "kind": kind, "attempt": task["attempts"],
                                                    "why": fail_line(last_err)})
                print(f"[forge] {task['id']} attempt {task['attempts']} failed verification. Diagnosis: {kind}", flush=True)
                # Self-heal: a broken verify_cmd is fixed once by the Architect. It is not the worker's fault.
                if kind in VERIFY_FAULTS and not task.get("verify_repaired"):
                    try:
                        new_cmd = repair_verify(root, arch_url, architect_model, task, with_diagnosis(last_err, kind) + inv_text(task))
                        task["verify_fix"] = {"old": task["verify_cmd"], "err": last_err[-1500:]}
                        task["verify_cmd"] = new_cmd
                        prev_ev = None
                        task["verify_repaired"] = True
                        task["attempts"] = max(0, task["attempts"] - 1)  # the repair does not cost a worker attempt
                        log_event(root, "verify_repaired", {"id": task["id"]})
                        append_progress(root, f"Repaired verify_cmd of `{task['id']}`.")
                        print(f"[forge] Repaired verify_cmd of {task['id']}, retrying.", flush=True)
                        save_tasks(root, state)
                        continue
                    except Exception as e:
                        print(f"[forge] verify repair failed for {task['id']}: {e}", flush=True)

            if passed:
                task["status"] = "done"
                save_tasks(root, state)
                committed = git_commit_all(root, f"forge({task['id']}): {task['title']}")
                log_event(root, "task_done", {"id": task["id"], "attempts": task["attempts"], "committed": committed})
                append_progress(root, f"PASS `{task['id']}` ({task['title']}) in {task['attempts']} attempt(s).")
                fix = task.pop("verify_fix", None)
                if fix:
                    try:
                        rule = learn_planner_lesson(arch_url, architect_model, task, fix["old"], task["verify_cmd"], fix["err"])
                        if rule:
                            log_event(root, "planner_lesson_learned", {"id": task["id"], "lesson": rule[:200]})
                    except Exception as e:
                        print(f"[forge] planner lesson failed: {e}", flush=True)
                if first_err:
                    try:
                        lesson = learn_lesson(arch_url, architect_model, stack, task, first_err)
                        if lesson:
                            log_event(root, "lesson_learned", {"id": task["id"], "stack": stack["id"], "lesson": lesson[:200]})
                    except Exception as e:
                        print(f"[forge] lesson extraction failed: {e}", flush=True)
                if fq.acceptance_files(root):
                    # Progress the user can trust: how many black-box tests the product passes now.
                    ar = task_ar or fq.run_acceptance(root)
                    if task_ar is None:
                        note_restored(root, ar)
                    now_pass = passing_tests(root, ar)
                    if now_pass is not None:
                        state["acc_pass"] = sorted(now_pass)
                    state["acc_fp"] = acc_fingerprint(root)
                    log_event(root, "acceptance_progress", {"id": task["id"], "passed": ar["passed"], "total": ar["total"]})
                    print(f"[forge] acceptance tests after {task['id']}: {ar['passed']}/{ar['total']}", flush=True)
                    hist = state.setdefault("acc_hist", [])
                    hist.append(ar["passed"])
                    checks = state.get("integration_checks", 0)
                    # A command the tests call is unknown to the program although the code defines it: no need
                    # to wait for a stall, every later task would be built on code that never runs.
                    unwired_now = "" if any((t.get("must_wire") or t.get("must_serve")) and t["status"] == "pending"
                                            for t in tasks) else product_faults(root, ar.get("out", ""))["title"]
                    if checks < MAX_INTEGRATION_CHECKS and (unwired_now or (any(t["status"] == "pending" for t in tasks)
                            and acceptance_stalled(hist, ar["total"], state.get("integration_at", 0)) and stall_matters(hist, tasks))):
                        state["integration_checks"] = checks + 1
                        state["integration_at"] = len(hist)
                        try:
                            integration_check(root, arch_url, architect_model, stack, state, ar.get("out", ""), checks + 1)
                        except Exception as e:
                            print(f"[forge] integration check failed: {e}", flush=True)
                    save_tasks(root, state)
            else:
                attempt_diff = capture_attempt_diff(root)
                carry = save_carry(root, task, stack["id"])
                if carry:
                    log_event(root, "progress_carried", {"id": task["id"], "errors": carry["errors"]})
                git_rollback_working_tree(root)
                kind = task.get("last_diagnosis") or diagnose_failure(last_err)
                overtime = task.get("spent_s", 0) >= cap_s
                if overtime:
                    # One task must not eat the budget: smaller steps are the remedy, whatever the diagnosis says.
                    log_event(root, "task_overtime", {"id": task["id"], "minutes": round(task["spent_s"] / 60), "cap": round(cap_s / 60)})
                    print(f"[forge] {task['id']} used {task['spent_s'] // 60} min (cap {cap_s // 60:.0f}), splitting it.", flush=True)
                    last_err = (f"[forge] This task used {task['spent_s'] // 60} minutes without passing. "
                                "Split it into smaller steps that each pass alone.\n" + last_err)
                if task["depth"] < max_depth and (kind not in NO_SPLIT or overtime):
                    try:
                        children = split_task_recursively(root, arch_url, architect_model, task, with_diagnosis(last_err, kind) + inv_text(task), attempt_diff)
                        if children:
                            task["status"] = "split"
                            if carry:  # the first step continues from the failed code
                                children[0]["carry_in"] = carry
                            idx = tasks.index(task)
                            tasks[idx + 1 : idx + 1] = children
                            rewire_dependencies(tasks, task["id"], children[-1]["id"])
                            save_tasks(root, state)
                            continue
                    except Exception as e:
                        print(f"[forge] Split failed for {task['id']}: {e}", flush=True)
                # Last rung before BLOCKED: rewrite description and verify once, with a fresh attempt budget.
                if not task.get("rewritten"):
                    try:
                        obj = rewrite_task(root, arch_url, architect_model, task, with_diagnosis(last_err, kind) + inv_text(task), attempt_diff)
                        task["description"] = obj["description"]
                        task["verify_cmd"] = obj["verify_cmd"]
                        task["rewritten"] = True
                        task["verify_repaired"] = False
                        task["attempts"] = 0
                        task["status"] = "pending"  # next_ready_task only picks pending nodes
                        if carry:
                            task["carry_in"] = carry
                        log_event(root, "task_rewritten", {"id": task["id"], "depth": task["depth"]})
                        append_progress(root, f"Rewrote `{task['id']}` (description and verify_cmd) after depth-limit failure.")
                        save_tasks(root, state)
                        continue
                    except Exception as e:
                        print(f"[forge] rewrite failed for {task['id']}: {e}", flush=True)
                if carry and task.get("carry_retries", 0) < CARRY_RETRIES:
                    # Every remedy is used, but this attempt left fewer compile errors than the code it started from.
                    # Progress earns one more round from that code. save_carry needs strictly fewer errors each time.
                    task["carry_retries"] = task.get("carry_retries", 0) + 1
                    task["attempts"] = 0
                    task["status"] = "pending"
                    task["carry_in"] = carry
                    log_event(root, "carry_retry", {"id": task["id"], "errors": carry["errors"], "round": task["carry_retries"]})
                    append_progress(root, f"`{task['id']}` is {carry['errors']} compile error(s) from building: one more round from that code.")
                    save_tasks(root, state)
                    continue
                task["status"] = "blocked"
                task["last_error"] = last_err[:1500]
                if carry:  # an unblock or a replan starts from the closest code
                    task["carry_in"] = carry
                save_tasks(root, state)
                log_event(root, "task_blocked", {"id": task["id"], "depth": task["depth"]})
                append_progress(root, f"BLOCKED `{task['id']}` at depth {task['depth']}.")

        elapsed_m = round((time.time() - t_start) / 60.0, 2)
        print(f"\n[forge] Run finished in {elapsed_m} min. exit={exit_code}", flush=True)
        log_event(root, "run_finished", {"exit": exit_code, "minutes": elapsed_m})
        print_status(root)
        return exit_code
    finally:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        finally:
            lock_handle.close()


def print_status(root: pathlib.Path):
    state = load_tasks(root)
    tasks = state.get("tasks", [])
    counts = {}
    for t in tasks:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    print(f"=== local-forge status ({root}) ===")
    print(f"Milestone: {state.get('milestone', 1)} | Total nodes: {len(tasks)} | {counts}")
    for t in tasks:
        indent = "  " * t.get("depth", 0)
        icon = {"done": "✅", "pending": "⏳", "in_progress": "🔄", "split": "🌿", "blocked": "❌"}.get(t["status"], "?")
        print(f"  {indent}{icon} {t['id']} [{t['status']}] {t['title']} (attempts={t.get('attempts',0)})")


def main():
    ap = argparse.ArgumentParser(prog="local-forge", description="Autonomous Recursive Divide-and-Conquer Local Coding Engine")
    ap.add_argument("--version", action="version", version=f"local-forge {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Generate SPEC.md, CONTRACT.md, and atomic DAG .forge/tasks.json")
    p_plan.add_argument("--dir", default=".")
    p_plan.add_argument("--idea", help="Inline idea text or path to a markdown/text file", required=True)
    p_plan.add_argument("--api-url", default=DEFAULT_API)
    p_plan.add_argument("--model", default=DEFAULT_MODEL)
    p_plan.add_argument("--stack", choices=list(STACKS), help="Technology. Default: detected from project files or the idea text")

    p_run = sub.add_parser("run", help="Execute the recursive Ralph Loop autonomously")
    p_run.add_argument("--dir", default=".")
    p_run.add_argument("--api-url", default=DEFAULT_API)
    p_run.add_argument("--architect-model", default=DEFAULT_MODEL)
    p_run.add_argument("--worker-model", default=DEFAULT_MODEL)
    p_run.add_argument("--hours", type=float, default=15.0, help="Time budget in hours (default: 15)")
    p_run.add_argument("--max-depth", type=int, default=3, help="Max recursive split depth (default: 3)")
    p_run.add_argument("--continuous", action="store_true", help="Keep expanding milestones until time budget expires or COMPLETE")
    p_run.add_argument("--prevent-sleep", action="store_true", help="Re-exec under macOS caffeinate -i to prevent sleep")
    p_run.add_argument("--unblock", action="store_true", help="Reset blocked nodes back to pending on startup")
    p_run.add_argument("--replan", action="store_true", help="Ask the Architect for a new approach to each blocked node on startup")
    p_run.add_argument("--stack", choices=list(STACKS), help="Override the saved stack for this run")
    p_run.add_argument("--architect-api-url", default=os.environ.get("FORGE_ARCHITECT_API_URL"),
                       help="OpenAI-compatible endpoint for Architect roles (plan repair, split, rewrite, fixes). Default: --api-url")
    p_run.add_argument("--max-fix-rounds", type=int, default=2, help="Acceptance fix rounds before giving up (default: 2)")

    p_run.add_argument("--max-milestones", type=int, default=8, help="Continuous mode: stop after this many milestones (default: 8)")

    p_st = sub.add_parser("status", help="Show DAG status and progress")
    p_st.add_argument("--dir", default=".")

    import forge_auto  # noqa: E402  (same folder; adds start, ps, stop, supervise, doctor)
    forge_auto.add_commands(sub)

    args = ap.parse_args()
    if getattr(args, "auto_handler", None):
        sys.exit(args.auto_handler(args) or 0)
    root = pathlib.Path(args.dir).resolve()
    root.mkdir(parents=True, exist_ok=True)

    if args.cmd == "plan":
        idea_path = pathlib.Path(args.idea)
        idea_text = idea_path.read_text(encoding="utf-8") if idea_path.exists() and idea_path.is_file() else args.idea
        run_plan(root, args.api_url, args.model, idea_text, stack_override=args.stack)
    elif args.cmd == "run":
        if args.prevent_sleep and shutil.which("caffeinate") and not os.environ.get("FORGE_CAFFEINATED"):
            env = {**os.environ, "FORGE_CAFFEINATED": "1"}
            os.execvpe("caffeinate", ["caffeinate", "-i", sys.executable, *sys.argv], env)
        code = run_loop(root, args.api_url, args.architect_model, args.worker_model, args.hours, args.max_depth, args.continuous, unblock=args.unblock, replan=args.replan, stack_override=args.stack,
                 architect_api_url=args.architect_api_url, max_fix_rounds=args.max_fix_rounds, max_milestones=args.max_milestones)
        sys.exit(code)
    elif args.cmd == "status":
        print_status(root)


if __name__ == "__main__":
    main()
