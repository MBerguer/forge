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
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_API = os.environ.get("FORGE_API_URL", "http://127.0.0.1:1234/v1")
DEFAULT_MODEL = os.environ.get("FORGE_MODEL", "qwen3.8-35b-a3b-distill")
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
    res = subprocess.run(cmd, shell=True, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    return res.returncode, res.stdout, res.stderr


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
    run_sh("git add -A", root)
    safe_msg = msg.replace('"', "'")
    rc, _, _ = run_sh(f'git commit -q -m "{safe_msg}"', root)
    return rc == 0


def git_rollback_working_tree(root: pathlib.Path):
    """Revert uncommitted edits and remove untracked non-.forge files after a failed node."""
    run_sh("git checkout -- .", root)
    run_sh("git clean -fd -e .forge", root)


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


def exec_tool(root: pathlib.Path, name: str, args: dict) -> str:
    try:
        if name == "write_file":
            p = safe_path(root, args["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args["content"], encoding="utf-8")
            return f"Wrote {args['path']} ({len(args['content'])} bytes)"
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
            return json.loads(c)
        except Exception:
            pass
    # Fallback: find first { ... } or [ ... ]
    for open_ch, close_ch in [("{", "}"), ("[", "]")]:
        i = text.find(open_ch)
        j = text.rfind(close_ch)
        if i != -1 and j != -1 and j > i:
            try:
                return json.loads(text[i : j + 1])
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


def call_llm(api_url: str, model: str, messages: list, tools: list | None = None, max_tokens: int = 8192, retries: int = 3):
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
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            t0 = time.perf_counter()
            with urllib.request.urlopen(req, timeout=900) as resp:
                data = json.loads(resp.read())
            dt = round(time.perf_counter() - t0, 2)
            ch = data["choices"][0]
            return ch["message"], ch.get("finish_reason"), data.get("usage") or {}, dt
        except Exception as e:
            last_err = e
            wait_s = min(30, 5 * attempt)
            print(f"[forge] LLM call error (attempt {attempt}/{retries}): {e} — retrying in {wait_s}s", flush=True)
            time.sleep(wait_s)
    raise RuntimeError(f"LLM call failed after {retries} retries: {last_err}")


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


def rewire_dependencies(tasks: list[dict], parent_id: str, last_child_id: str):
    """Any task depending on a split parent now depends on its final child node."""
    for t in tasks:
        deps = t.get("depends_on") or []
        if parent_id in deps:
            t["depends_on"] = [last_child_id if d == parent_id else d for d in deps]


# =========================
# PHASE 1: ARCHITECT (PLAN)
# =========================
def run_plan(root: pathlib.Path, api_url: str, model: str, idea_text: str):
    ensure_git(root)
    fdir = forge_dir(root)
    (fdir / "IDEA.md").write_text(idea_text, encoding="utf-8")

    existing_files = list_project_files(root)
    sys_prompt = (
        "You are a Staff Software Architect designing a rock-solid, local-first implementation plan "
        "using Dijkstra's stepwise refinement and divide-and-conquer.\n"
        "Output ONLY a single valid JSON object with keys:\n"
        '  "spec_md": string (clear architecture & feature specification),\n'
        '  "contract_md": string (exact shared API routes, JSON payloads, status enums, exported functions, file paths),\n'
        '  "tasks": array of 4 to 10 ATOMIC, sequentially ordered tasks. Each task MUST have:\n'
        '    - "id": "T1", "T2", ...\n'
        '    - "title": short imperative title\n'
        '    - "description": exact self-contained instructions (max 1-2 files owned per task)\n'
        '    - "depends_on": list of prior task IDs\n'
        '    - "files_owned": list of relative file paths this task creates/edits\n'
        '    - "verify_cmd": a fast, deterministic shell command executed directly in the project root returning exit 0 ONLY if this task works '
        '(e.g. "node --check src/store.js && node --test tests/store.test.js"). NEVER use `cd /tmp && cp ...` or commands that hang/listen forever.\n'
        "CRITICAL RULES:\n"
        "- Prefer zero external dependencies or standard toolchains already installed.\n"
        "- NEVER mix TypeScript (.ts) files with plain `node -e \"require(...)\"`! Use pure Node.js CommonJS (.js) unless `tsx` is installed and used in every verify_cmd.\n"
        "- Servers MUST export createServer() and only call listen() when executed directly (require.main === module).\n"
        "- Keep each task small enough for a focused local coding worker with a fresh 4K-token context."
    )
    user_prompt = (
        f"Project Idea:\n{idea_text}\n\n"
        f"Existing files in workspace:\n{chr(10).join(existing_files) or '(empty)'}\n\n"
        "Return ONLY the JSON object."
    )

    print(f"[forge:plan] Calling Architect ({model})...", flush=True)
    msg, _, usage, dt = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}], max_tokens=8192)
    plan = extract_json_block(msg.get("content") or "")

    (fdir / "SPEC.md").write_text(plan["spec_md"], encoding="utf-8")
    (fdir / "CONTRACT.md").write_text(plan["contract_md"], encoding="utf-8")

    tasks = []
    for raw in plan.get("tasks", []):
        tasks.append({
            "id": raw["id"],
            "title": raw["title"],
            "description": raw["description"],
            "depends_on": raw.get("depends_on") or [],
            "files_owned": raw.get("files_owned") or [],
            "verify_cmd": raw.get("verify_cmd") or "true",
            "depth": 0,
            "status": "pending",
            "attempts": 0,
            "max_attempts": 2,
        })

    save_tasks(root, {"milestone": 1, "tasks": tasks})
    log_event(root, "plan_created", {"model": model, "dt_s": dt, "task_count": len(tasks), "usage": usage})
    append_progress(root, f"Architect ({model}) created plan with {len(tasks)} atomic tasks in {dt}s.")
    git_commit_all(root, f"forge(plan): SPEC, CONTRACT, and {len(tasks)}-task DAG")
    print(f"[forge:plan] Created {len(tasks)} tasks in {dt}s -> .forge/tasks.json", flush=True)


# =========================
# PHASE 2: RECURSIVE SPLIT
# =========================
def split_task_recursively(root: pathlib.Path, api_url: str, model: str, task: dict, last_error: str) -> list[dict]:
    contract = (forge_dir(root) / "CONTRACT.md").read_text(encoding="utf-8")
    sys_prompt = (
        "You are a Divide-and-Conquer Decomposition Specialist. An atomic coding task failed verification "
        "twice. Break it into 2 or 3 MUCH SIMPLER, strictly sequential sub-tasks that isolate the root cause.\n"
        "Output ONLY a JSON array of sub-task objects, each with:\n"
        '  "id", "title", "description", "depends_on", "files_owned", "verify_cmd".\n'
        f'Use IDs "{task["id"]}.1", "{task["id"]}.2", etc. The first child inherits depends_on={task["depends_on"]}; '
        "each subsequent child depends on the previous child. verify_cmd MUST terminate cleanly (never hang)."
    )
    user_prompt = (
        f"Shared Contract:\n{contract[:4000]}\n\n"
        f"Failed Task:\n{json.dumps(task, indent=2)}\n\n"
        f"Last Verification Error:\n{last_error[:3000]}\n\n"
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
            "max_attempts": 2,
        })
        prev_id = cid

    log_event(root, "task_split", {"parent": task["id"], "children": [c["id"] for c in children], "dt_s": dt})
    append_progress(root, f"Split `{task['id']}` into `{', '.join(c['id'] for c in children)}` after failure.")
    return children


# =========================
# PHASE 3: RALPH WORKER
# =========================
def execute_worker_node(root: pathlib.Path, api_url: str, model: str, task: dict, prior_error: str = "") -> tuple[bool, str]:
    """Run a single atomic task in a FRESH context window (Ralph Loop), then run verify_cmd."""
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
        "Use write_file to create/update files and run_bash to test them. "
        "Do NOT modify unrelated files. Finish concisely once verify_cmd passes."
    )
    user_parts = [
        f"## Assigned Task [{task['id']}]: {task['title']}\n{task['description']}",
        f"## Files Owned\n{', '.join(task.get('files_owned') or [])}",
        f"## Required Verification Command\n`{task['verify_cmd']}`",
        f"## Shared Contract (.forge/CONTRACT.md)\n{contract[:5000]}",
        f"## Current Project Files\n" + ("\n".join(files[:60]) or "(empty)"),
    ]
    if existing_snippets:
        user_parts.append("## Existing Owned Files\n" + "\n\n".join(existing_snippets))
    if prior_error:
        user_parts.append(f"## Previous Attempt Failed — Fix This Exact Error\n```\n{prior_error[:3000]}\n```")

    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]

    for turn in range(1, 9):
        msg, finish, usage, dt = call_llm(api_url, model, messages, tools=WORKER_TOOLS, max_tokens=8192)
        tcs = msg.get("tool_calls") or []
        content = msg.get("content") or ""
        print(
            f"  [worker:{task['id']}] turn={turn} dt={dt}s tcs={len(tcs)} "
            f"in={usage.get('prompt_tokens',0)} out={usage.get('completion_tokens',0)}",
            flush=True,
        )
        asst = {"role": "assistant", "content": content if content else None}
        if tcs:
            asst["tool_calls"] = tcs
        messages.append(asst)
        if not tcs:
            break
        for tc in tcs:
            fn = tc["function"]
            try:
                args = json.loads(fn.get("arguments", "{}")) if isinstance(fn.get("arguments"), str) else fn.get("arguments", {})
            except Exception as e:
                res = f"ERROR parsing JSON args: {e}"
            else:
                res = exec_tool(root, fn["name"], args)
            messages.append({"role": "tool", "tool_call_id": tc["id"], "name": fn["name"], "content": res})

    # Deterministic Verification Gate (ground truth)
    rc, out, err = run_sh(task["verify_cmd"], root, timeout=120)
    combined = (out + "\n" + err).strip()
    passed = rc == 0
    print(f"  [verify:{task['id']}] cmd=`{task['verify_cmd']}` -> {'PASS' if passed else f'FAIL (exit={rc})'}", flush=True)
    return passed, combined


# =========================
# PHASE 4: CONTINUOUS MILESTONE EXPANSION (15h MODE)
# =========================
def expand_next_milestone(root: pathlib.Path, api_url: str, model: str, milestone_num: int) -> list[dict]:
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
        f'Use task IDs "M{milestone_num}-T1", "M{milestone_num}-T2", etc.'
    )
    user_prompt = (
        f"## SPEC.md\n{spec[:5000]}\n\n"
        f"## CONTRACT.md\n{contract[:3000]}\n\n"
        f"## Current Files\n" + "\n".join(files) + "\n\n"
        f"## Recent Git Commits\n{git_log}\n\n"
        "Return ONLY the JSON object."
    )
    print(f"[forge:milestone] Auditing repo for Milestone {milestone_num} ({model})...", flush=True)
    msg, _, _, dt = call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}], max_tokens=4096)
    res = extract_json_block(msg.get("content") or "")
    if res.get("complete") or not res.get("tasks"):
        append_progress(root, f"Milestone {milestone_num} audit declared project COMPLETE: {res.get('rationale','')}")
        return []

    new_tasks = []
    for raw in res["tasks"][:5]:
        new_tasks.append({
            "id": raw["id"],
            "title": raw["title"],
            "description": raw["description"],
            "depends_on": raw.get("depends_on") or [],
            "files_owned": raw.get("files_owned") or [],
            "verify_cmd": raw.get("verify_cmd") or "true",
            "depth": 0,
            "status": "pending",
            "attempts": 0,
            "max_attempts": 2,
        })
    log_event(root, "milestone_expanded", {"milestone": milestone_num, "count": len(new_tasks), "dt_s": dt})
    append_progress(root, f"Milestone {milestone_num} added {len(new_tasks)} tasks: {res.get('rationale','')[:160]}")
    return new_tasks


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
        raise SystemExit(f"[forge] Another local-forge instance is already running on {root}. Exiting.")
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


def run_loop(root: pathlib.Path, api_url: str, architect_model: str, worker_model: str, max_hours: float, max_depth: int, continuous: bool, unblock: bool = False):
    ensure_git(root)
    lock_handle = acquire_lock(root)
    try:
        # Crash recovery: reset any stale in_progress nodes (and optionally blocked nodes)
        state = load_tasks(root)
        recovered = []
        for t in state.get("tasks", []):
            if t.get("status") == "in_progress":
                t["status"] = "pending"
                recovered.append(t["id"])
            elif unblock and t.get("status") == "blocked":
                t["status"] = "pending"
                t["attempts"] = 0
                t.pop("last_error", None)
                recovered.append(f"{t['id']}(unblocked)")
        if recovered:
            save_tasks(root, state)
            append_progress(root, f"Startup recovery reset nodes to pending: {', '.join(recovered)}")
            print(f"[forge] Recovered nodes to pending: {', '.join(recovered)}", flush=True)

        deadline = time.time() + max_hours * 3600.0
        t_start = time.time()

        while time.time() < deadline:
            state = load_tasks(root)
            tasks = state["tasks"]
            task = next_ready_task(tasks)

            if task is None:
                pending_left = [t for t in tasks if t["status"] == "pending"]
                if pending_left:
                    print(f"[forge] {len(pending_left)} tasks blocked by failed dependencies. Stopping.", flush=True)
                    break
                if continuous and time.time() + 180 < deadline:
                    next_m = state.get("milestone", 1) + 1
                    more = expand_next_milestone(root, api_url, architect_model, next_m)
                    if more:
                        state["milestone"] = next_m
                        state["tasks"].extend(more)
                        save_tasks(root, state)
                        continue
                print("[forge] All DAG tasks completed!", flush=True)
                break

            print(f"\n[forge] >>> Starting {task['id']} (depth={task['depth']}): {task['title']}", flush=True)
            task["status"] = "in_progress"
            save_tasks(root, state)

            passed = False
            last_err = ""
            while task["attempts"] < task.get("max_attempts", 2) and time.time() < deadline:
                task["attempts"] += 1
                save_tasks(root, state)
                passed, last_err = execute_worker_node(root, api_url, worker_model, task, prior_error=last_err)
                if passed:
                    break
                print(f"[forge] {task['id']} attempt {task['attempts']} failed verification.", flush=True)

            if passed:
                task["status"] = "done"
                save_tasks(root, state)
                committed = git_commit_all(root, f"forge({task['id']}): {task['title']}")
                log_event(root, "task_done", {"id": task["id"], "attempts": task["attempts"], "committed": committed})
                append_progress(root, f"PASS `{task['id']}` ({task['title']}) in {task['attempts']} attempt(s).")
            else:
                git_rollback_working_tree(root)
                if task["depth"] < max_depth:
                    try:
                        children = split_task_recursively(root, api_url, architect_model, task, last_err)
                        if children:
                            task["status"] = "split"
                            idx = tasks.index(task)
                            tasks[idx + 1 : idx + 1] = children
                            rewire_dependencies(tasks, task["id"], children[-1]["id"])
                            save_tasks(root, state)
                            continue
                    except Exception as e:
                        print(f"[forge] Split failed for {task['id']}: {e}", flush=True)
                task["status"] = "blocked"
                task["last_error"] = last_err[:1500]
                save_tasks(root, state)
                log_event(root, "task_blocked", {"id": task["id"], "depth": task["depth"]})
                append_progress(root, f"BLOCKED `{task['id']}` at depth {task['depth']}.")

        elapsed_m = round((time.time() - t_start) / 60.0, 2)
        print(f"\n[forge] Run finished in {elapsed_m} min.", flush=True)
        print_status(root)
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
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Generate SPEC.md, CONTRACT.md, and atomic DAG .forge/tasks.json")
    p_plan.add_argument("--dir", default=".")
    p_plan.add_argument("--idea", help="Inline idea text or path to a markdown/text file", required=True)
    p_plan.add_argument("--api-url", default=DEFAULT_API)
    p_plan.add_argument("--model", default=DEFAULT_MODEL)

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

    p_st = sub.add_parser("status", help="Show DAG status and progress")
    p_st.add_argument("--dir", default=".")

    args = ap.parse_args()
    root = pathlib.Path(args.dir).resolve()
    root.mkdir(parents=True, exist_ok=True)

    if args.cmd == "plan":
        idea_path = pathlib.Path(args.idea)
        idea_text = idea_path.read_text(encoding="utf-8") if idea_path.exists() and idea_path.is_file() else args.idea
        run_plan(root, args.api_url, args.model, idea_text)
    elif args.cmd == "run":
        if args.prevent_sleep and shutil.which("caffeinate") and not os.environ.get("FORGE_CAFFEINATED"):
            env = {**os.environ, "FORGE_CAFFEINATED": "1"}
            os.execvpe("caffeinate", ["caffeinate", "-i", sys.executable, *sys.argv], env)
        run_loop(root, args.api_url, args.architect_model, args.worker_model, args.hours, args.max_depth, args.continuous, unblock=args.unblock)
    elif args.cmd == "status":
        print_status(root)


if __name__ == "__main__":
    main()
