#!/usr/bin/env python3
"""
forge_auto: the one-prompt front door for local-forge.

  local-forge start "reimplementá mitame en go"     # intake, doctor, folder, dashboard, supervisor
  local-forge ps                                     # every project: state, progress, dashboard URL
  local-forge stop <project>                         # stop supervisor, run and dashboard
  local-forge doctor [--stack go]                    # check the machine before a run

Intake turns the prompt into a project config (name, stack, idea, hours). Rules found in the prompt itself
(a language, "24 horas") always win over the model. The doctor checks the LLM server, the toolchain, git
and disk, and starts the LM Studio server when it is down.

The supervisor owns a project for its whole budget. It plans when no plan exists, runs local-forge, and
reads the run's exit code to decide what is next: finish, restart after a crash or a stall, retry blocked
nodes with --unblock, or give acceptance one more set of fix rounds. Its state lives in
.forge/supervisor.json, which the dashboard and `ps` read.
"""

import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
LF_PATH = HERE / "local_forge.py"
DASH_PATH = HERE / "forge_dash.py"
REGISTRY = pathlib.Path(os.environ.get("FORGE_HOME", pathlib.Path.home() / ".local-forge")) / "projects.json"
PROJECTS_ROOT = pathlib.Path(os.environ.get("FORGE_PROJECTS_ROOT", pathlib.Path.home() / "src"))
DEFAULT_HOURS = 24.0
STALL_MINUTES = float(os.environ.get("FORGE_STALL_MINUTES", "50"))  # worst LLM retry chain is about 46 min
MAX_CRASH_RESTARTS = 8
BACKOFF_BASE = float(os.environ.get("FORGE_BACKOFF_BASE", "30"))  # seconds; doubles per crash, capped at 10 min
MAX_UNBLOCKS = 2  # blocked runs in a row that finish no task; a run that makes progress resets the count
MAX_ACCEPT_RETRIES = 1  # fix sets in a row that do not raise the acceptance score
MAX_EXTENSIONS = int(os.environ.get("FORGE_MAX_EXTENSIONS", "3"))  # budget extensions while the run keeps making progress
MAX_EXTEND_HOURS = 12.0  # one extension never asks for more than this
MAX_REPLANS = 3  # after the retries run out, the Architect re-plans the blocked part, while at least half an hour is left


def _lf():
    """local_forge as a module (it is also the CLI). Imported lazily to avoid a cycle at import time."""
    import importlib.util
    if "local_forge" in sys.modules:
        return sys.modules["local_forge"]
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "run_loop") and hasattr(main, "STACKS"):
        return main
    spec = importlib.util.spec_from_file_location("local_forge", LF_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["local_forge"] = mod
    spec.loader.exec_module(mod)
    return mod


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_json(p: pathlib.Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json(p: pathlib.Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(p)


def pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def kill_group(pid, sig=signal.SIGTERM):
    if not pid_alive(pid):
        return
    try:
        os.killpg(os.getpgid(int(pid)), sig)
    except (OSError, ValueError):
        try:
            os.kill(int(pid), sig)
        except OSError:
            pass


# =========================
# INTAKE: prompt -> project config
# =========================
def slugify(text: str, limit: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:limit].strip("-") or "project"


def known_projects(root: pathlib.Path) -> list[dict]:
    """Folders under the projects root that hold an idea, so a prompt can reuse one by name."""
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        idea = d / "IDEA.md" if (d / "IDEA.md").is_file() else d / ".forge" / "IDEA.md"
        if not idea.is_file():
            continue
        text = idea.read_text(encoding="utf-8", errors="ignore")
        title = next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), d.name)
        out.append({"name": d.name, "dir": str(d), "title": title, "excerpt": text[:400]})
    return out


def prompt_hours(prompt: str) -> float | None:
    """'24 horas', '15-30 horas', '10h': the largest number wins."""
    m = re.search(r"(\d+(?:[.,]\d+)?)(?:\s*(?:-|a|to)\s*(\d+(?:[.,]\d+)?))?\s*(?:h|hs|hrs?|horas?|hours?)\b", prompt, re.I)
    if not m:
        return None
    vals = [float(x.replace(",", ".")) for x in m.groups() if x]
    return max(vals) if vals else None


def match_known(prompt: str, known: list[dict]) -> dict | None:
    """A known project whose folder name or title word appears in the prompt."""
    pl = prompt.lower()
    for k in known:
        words = {k["name"].lower()} | {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]{3,}", k["title"])[:2]}
        if any(re.search(rf"\b{re.escape(w)}\b", pl) for w in words):
            return k
    return None


REUSE_MAX_PROMPT = 300  # a longer prompt carries its own idea; a short one ("mitame en go") may point at a known project


def clean_prompt(prompt: str) -> str:
    """Drop chat artifacts: a lone leading slash, surrounding blank lines."""
    lines = prompt.strip().splitlines()
    if lines and lines[0].strip().startswith("/"):
        lines[0] = lines[0].strip().lstrip("/").strip()
    return "\n".join(lines).strip()


def intake(prompt: str, root: pathlib.Path = PROJECTS_ROOT, api_url: str | None = None, model: str | None = None,
           exclude: pathlib.Path | None = None) -> dict:
    lf = _lf()
    prompt = clean_prompt(prompt)
    api_url = api_url or os.environ.get("FORGE_ARCHITECT_API_URL") or lf.DEFAULT_API
    model = model or os.environ.get("FORGE_ARCHITECT_MODEL") or lf.DEFAULT_MODEL
    known = [k for k in known_projects(root) if not exclude or pathlib.Path(k["dir"]).resolve() != exclude.resolve()]
    if len(prompt) > REUSE_MAX_PROMPT:
        known = []
    cfg = {}
    sys_prompt = (
        "You turn a request into the config of an autonomous coding pipeline. Output ONLY a JSON object:\n"
        '{"project_name": short kebab-case name, "stack": one of ' + json.dumps(list(lf.STACKS)) + ",\n"
        ' "reuse_idea_from": the name of a known project whose idea the request reuses, or null,\n'
        ' "idea_md": the product idea in markdown (when reusing, only the extra notes from the request),\n'
        ' "hours": time budget in hours (1 to 48), "continuous": true to keep improving after the plan is done}'
    )
    user = f"Request:\n{prompt}\n\nKnown projects:\n" + "\n".join(f"- {k['name']}: {k['title']}" for k in known)
    try:
        msg, _, _, _ = lf.call_llm(api_url, model, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}],
                                   max_tokens=4096, retries=2)
        cfg = lf.extract_json_block(msg.get("content") or "") or {}
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception as e:  # intake still works without the model: the rules below fill every field
        cfg = {"_llm_error": str(e)[:200]}

    # Deterministic rules: what the prompt says explicitly beats what the model guessed.
    reuse = next((k for k in known if k["name"] == cfg.get("reuse_idea_from")), None) or match_known(prompt, known)
    stack = lf.detect_stack_id(pathlib.Path("/nonexistent"), prompt)
    if stack == "generic":
        stack = cfg.get("stack") if cfg.get("stack") in lf.STACKS else None
    if not stack and reuse:
        stack = lf.detect_stack_id(pathlib.Path("/nonexistent"), reuse["excerpt"])
    stack = stack or "generic"
    try:
        hours = float(prompt_hours(prompt) or cfg.get("hours") or DEFAULT_HOURS)
    except (TypeError, ValueError):
        hours = DEFAULT_HOURS
    hours = min(max(hours, 0.5), 72.0)
    base = slugify(cfg.get("project_name") or (reuse["name"] if reuse else " ".join(prompt.split()[:4])))
    if reuse and stack not in base:
        base = f"{slugify(reuse['name'])}-{stack}"
    idea = (cfg.get("idea_md") or "").strip()
    if len(prompt) > REUSE_MAX_PROMPT:
        # The user wrote the idea: keep their words verbatim and add the model's expansion as notes.
        idea = f"# {base.replace('-', ' ').title()}\n\n{prompt}\n" + (f"\n## Expanded notes (intake)\n{idea}\n" if idea else "")
    elif reuse:
        src = pathlib.Path(reuse["dir"])
        idea_src = src / "IDEA.md" if (src / "IDEA.md").is_file() else src / ".forge" / "IDEA.md"
        idea = idea_src.read_text(encoding="utf-8") + (f"\n\n## Notes from the request\n{idea}\n" if idea else "")
    elif not idea:
        idea = f"# {prompt.strip()[:80]}\n\n{prompt.strip()}\n"
    idea += (f"\n\n## Implementation (set by local-forge intake)\n- Stack: {stack}\n- Request: {prompt.strip()}\n"
             f"- Build it from scratch in this folder. Ignore any other stack named above.\n")
    return {"project_name": base, "stack": stack, "hours": round(hours, 2),
            "continuous": bool(cfg.get("continuous", True)), "reuse_idea_from": reuse["name"] if reuse else None,
            "idea_md": idea, "intake_model_error": cfg.get("_llm_error")}


# =========================
# DOCTOR: can this machine run the project?
# =========================
def llm_models(api_url: str, timeout: float = 5.0) -> list[str] | None:
    try:
        with urllib.request.urlopen(f"{api_url.rstrip('/')}/models", timeout=timeout) as r:
            return [m.get("id") for m in json.load(r).get("data", [])]
    except Exception:
        return None


def ensure_llm(api_url: str) -> bool:
    """Self-heal: start the LM Studio server when it is down and the lms CLI is installed."""
    if llm_models(api_url) is not None:
        return True
    lms = _lf().LMS_BIN
    if os.path.exists(lms) and re.search(r"127\.0\.0\.1|localhost", api_url):
        subprocess.run([lms, "server", "start"], capture_output=True, timeout=60)
        for _ in range(10):
            time.sleep(3)
            if llm_models(api_url) is not None:
                return True
    return False


def doctor(stack_id: str, root: pathlib.Path = PROJECTS_ROOT) -> list[dict]:
    lf = _lf()
    checks = []
    for role, url, model in (("worker", lf.DEFAULT_API, lf.DEFAULT_MODEL),
                             ("architect", os.environ.get("FORGE_ARCHITECT_API_URL") or lf.DEFAULT_API,
                              os.environ.get("FORGE_ARCHITECT_MODEL") or lf.DEFAULT_MODEL)):
        up = ensure_llm(url)
        models = llm_models(url) or []
        ok = up and (model in models or not models)
        checks.append({"check": f"llm {role}", "ok": ok,
                       "detail": f"{url} {model}" + ("" if ok else (" (server down)" if not up else " (model not listed)"))})
    stack = lf.STACKS.get(stack_id, lf.STACKS["generic"])
    rc, out, err = lf.run_sh(stack["toolchain"], pathlib.Path.home(), timeout=60)
    checks.append({"check": f"toolchain {stack_id}", "ok": rc == 0, "detail": (out or err).strip().splitlines()[0][:120] if (out or err).strip() else stack["toolchain"]})
    rc, out, _ = lf.run_sh("git --version", pathlib.Path.home(), timeout=20)
    checks.append({"check": "git", "ok": rc == 0, "detail": out.strip()})
    rc, out, err = lf.run_sh("python3 --version", pathlib.Path.home(), timeout=20)
    checks.append({"check": "python3 (acceptance harness)", "ok": rc == 0, "detail": (out or err).strip()})
    root.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(root).free / 1e9
    checks.append({"check": "disk", "ok": free_gb > 2, "detail": f"{free_gb:.0f} GB free in {root}"})
    return checks


# =========================
# START / PS / STOP
# =========================
def free_port(start: int = 8765, end: int = 8899) -> int:
    for p in range(start, end):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    raise RuntimeError("no free port for the dashboard")


def spawn_detached(cmd: list[str], log: pathlib.Path, cwd: pathlib.Path) -> int:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as fh:
        p = subprocess.Popen(cmd, cwd=str(cwd), stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})
    return p.pid


def register(project_dir: pathlib.Path):
    reg = read_json(REGISTRY, [])
    if str(project_dir) not in reg:
        reg.append(str(project_dir))
        write_json(REGISTRY, reg)


def unique_dir(root: pathlib.Path, name: str) -> pathlib.Path:
    d, n = root / name, 2
    while d.exists() and any(d.iterdir()):
        d, n = root / f"{name}-{n}", n + 1
    return d


def start_dashboard(project: pathlib.Path) -> int:
    port = free_port()
    pid = spawn_detached([sys.executable, str(DASH_PATH), "--dir", str(project), "--port", str(port), "--interval", "2"],
                         project / ".forge" / "dash.log", project)
    sup = read_json(project / ".forge" / "supervisor.json", {})
    sup.update({"dash_pid": pid, "dash_port": port})
    write_json(project / ".forge" / "supervisor.json", sup)
    return port


HERE_ALLOWED = {".git", ".claude", ".forge", ".gitignore", ".gitattributes", "LICENSE", "LICENSE.md", "README.md", "README",
                ".DS_Store", ".vscode", ".idea", "IDEA.md", ".github"}
FORGE_GITIGNORE = [".forge/*.log", ".forge/events.jsonl", ".forge/forge.lock", ".forge/supervisor.json", ".forge/*.tmp",
                   "node_modules/", "__pycache__/", ".DS_Store"]


def prepare_here(project: pathlib.Path, slug: str, force: bool) -> tuple[bool, str]:
    """Build inside the current repo: it must be (nearly) empty; old forge state is archived; main gets a work branch."""
    lf = _lf()
    extra = sorted(p.name for p in project.iterdir() if p.name not in HERE_ALLOWED)
    if extra and not force:
        return False, f"this folder already has code ({', '.join(extra[:6])}). Use an empty branch, or pass --force."
    sup = read_json(project / ".forge" / "supervisor.json", {})
    if pid_alive(sup.get("pid")):
        return False, "a forge supervisor is already running here. Use `local-forge ps` or stop it first."
    fd = project / ".forge"
    if fd.is_dir() and any(fd.rglob("*.json")):
        fd.rename(project / f".forge-archive-{time.strftime('%Y%m%d-%H%M%S')}")
    lf.ensure_git(project)
    _, branch, _ = lf.run_sh("git branch --show-current", project)
    branch = branch.strip()
    if branch in ("main", "master", ""):
        name, n = f"forge/{slug}", 2
        while lf.run_sh(f"git rev-parse --verify --quiet refs/heads/{name}", project)[0] == 0:
            name, n = f"forge/{slug}-{n}", n + 1
        lf.run_sh(f"git switch -q -c {name}", project)
        branch = name
    gi = project / ".gitignore"
    have = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    missing = [l for l in FORGE_GITIGNORE if l not in have]
    if missing:
        gi.write_text("\n".join(have + missing).strip() + "\n", encoding="utf-8")
    return True, branch


def cmd_start(args) -> int:
    prompt = (sys.stdin.read() if args.prompt_file == "-" else pathlib.Path(args.prompt_file).read_text(encoding="utf-8")) \
        if args.prompt_file else " ".join(args.prompt or [])
    prompt = prompt.strip()
    if not prompt:
        print("Tell me what to build: local-forge start \"...\"")
        return 1
    lf = _lf()
    root = pathlib.Path(args.root).expanduser()
    say = (lambda *a: None) if args.json else (lambda *a: print(*a, flush=True))
    say("[start] reading the request...")
    here = pathlib.Path.cwd() if args.here else None
    if here is not None:
        rc, top, _ = lf.run_sh("git rev-parse --show-toplevel", here)
        here = pathlib.Path(top.strip()) if rc == 0 and top.strip() else here
    cfg = intake(prompt, root, exclude=here)
    say(f"[start] project {cfg['project_name']} · stack {cfg['stack']} · {cfg['hours']} h"
        + (f" · idea from {cfg['reuse_idea_from']}" if cfg["reuse_idea_from"] else ""))
    checks = doctor(cfg["stack"], root)
    failed = [c for c in checks if not c["ok"]]
    for c in checks:
        say(f"  {'ok ' if c['ok'] else 'FAIL'} {c['check']}: {c['detail']}")
    if failed or args.dry_run:
        result = {"ok": not failed, "dry_run": args.dry_run, "config": {k: v for k, v in cfg.items() if k != "idea_md"}, "checks": checks}
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        elif failed:
            print("[start] fix the failed checks and run the same command again.")
        return 1 if failed else 0
    branch = None
    if here is not None:
        project = here
        ok, info = prepare_here(project, cfg["project_name"], args.force)
        if not ok:
            print(json.dumps({"ok": False, "error": info}) if args.json else f"[start] {info}")
            return 1
        branch = info
        say(f"[start] building in {project} on branch {branch}")
    else:
        project = unique_dir(root, cfg["project_name"])
        project.mkdir(parents=True, exist_ok=True)
    (project / "IDEA.md").write_text(cfg["idea_md"], encoding="utf-8")
    lf.ensure_git(project)
    lf.save_stack(project, cfg["stack"])
    write_json(project / ".forge" / "auto.json", {"prompt": prompt, "created": now_iso(), **{k: v for k, v in cfg.items() if k != "idea_md"}})
    port = start_dashboard(project)
    sup_cmd = [sys.executable, str(LF_PATH), "supervise", "--dir", str(project), "--hours", str(cfg["hours"])]
    if cfg["continuous"]:
        sup_cmd.append("--continuous")
    if shutil.which("caffeinate"):
        sup_cmd = ["caffeinate", "-i", *sup_cmd]
    spawn_detached(sup_cmd, project / ".forge" / "supervisor.log", project)
    register(project)
    result = {"ok": True, "project": str(project), "branch": branch, "dashboard": f"http://127.0.0.1:{port}",
              "config": {k: v for k, v in cfg.items() if k != "idea_md"}}
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        say(f"[start] running in {project}\n[start] dashboard {result['dashboard']}\n[start] check with: local-forge ps")
    return 0


def project_summary(project: pathlib.Path) -> dict:
    sup = read_json(project / ".forge" / "supervisor.json", {})
    tasks = read_json(project / ".forge" / "tasks.json", {}).get("tasks", [])
    leaves = [t for t in tasks if t.get("status") != "split"]
    done = sum(1 for t in leaves if t.get("status") == "done")
    state = sup.get("state", "unknown")
    if state not in ("finished", "stopped", "failed") and sup.get("pid") and not pid_alive(sup.get("pid")):
        state = "dead"  # the supervisor itself died; `start` or `resume` brings it back
    return {"name": project.name, "dir": str(project), "state": state, "phase": sup.get("phase"),
            "done": done, "total": len(leaves), "restarts": sup.get("restarts", 0),
            "dashboard": f"http://127.0.0.1:{sup['dash_port']}" if sup.get("dash_port") and pid_alive(sup.get("dash_pid")) else None,
            "last_decision": sup.get("last_decision")}


def find_project(name: str) -> pathlib.Path | None:
    for d in read_json(REGISTRY, []):
        p = pathlib.Path(d)
        if p.name == name or str(p) == name:
            return p
    p = pathlib.Path(name).expanduser()
    return p if (p / ".forge").is_dir() else None


def cmd_ps(args) -> int:
    rows = [project_summary(pathlib.Path(d)) for d in read_json(REGISTRY, []) if (pathlib.Path(d) / ".forge").is_dir()]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
        return 0
    if not rows:
        print("No projects yet. Start one with: local-forge start \"...\"")
    for r in rows:
        print(f"{r['name']:<28} {r['state']:<10} {r['done']}/{r['total']:<4} restarts={r['restarts']:<2} {r['dashboard'] or '-'}  {r['last_decision'] or ''}")
    return 0


def cmd_stop(args) -> int:
    project = find_project(args.project)
    if not project:
        print(f"Unknown project: {args.project}")
        return 1
    sup_path = project / ".forge" / "supervisor.json"
    sup = read_json(sup_path, {})
    for key in ("pid", "child_pid", "dash_pid"):
        kill_group(sup.get(key))
    sup.update({"state": "stopped", "stopped_at": now_iso()})
    write_json(sup_path, sup)
    print(json.dumps({"ok": True, "project": str(project)}) if args.json else f"Stopped {project.name}.")
    return 0


def cmd_resume(args) -> int:
    """Bring a stopped or dead project back with the budget it has left."""
    project = find_project(args.project)
    if not project:
        print(f"Unknown project: {args.project}")
        return 1
    sup = read_json(project / ".forge" / "supervisor.json", {})
    if pid_alive(sup.get("pid")):
        print(f"{project.name} is already running.")
        return 0
    if sup.get("state") == "finished" and sup.get("last_exit") not in (None, 0):
        # A resume after a failed finish is a fresh try: acceptance gets its fix rounds and checks back.
        lf = _lf()
        state = lf.load_tasks(project)
        state.update({"fix_round": 0, "integration_checks": 0, "integration_at": len(state.get("acc_hist", []))})
        lf.save_tasks(project, state)
    auto = read_json(project / ".forge" / "auto.json", {})
    hours = max(0.5, (sup.get("deadline_ts", 0) - time.time()) / 3600) if sup.get("deadline_ts") else auto.get("hours", DEFAULT_HOURS)
    if getattr(args, "hours", None):
        hours = float(args.hours)   # more time for a run whose budget is used
    if not pid_alive(sup.get("dash_pid")):
        start_dashboard(project)
    cmd = [sys.executable, str(LF_PATH), "supervise", "--dir", str(project), "--hours", f"{hours:.2f}"]
    if auto.get("continuous", True):
        cmd.append("--continuous")
    if shutil.which("caffeinate"):
        cmd = ["caffeinate", "-i", *cmd]
    spawn_detached(cmd, project / ".forge" / "supervisor.log", project)
    print(f"Resumed {project.name} with {hours:.1f} h left.")
    return 0


def cmd_doctor(args) -> int:
    checks = doctor(args.stack)
    if args.json:
        print(json.dumps(checks))
    else:
        for c in checks:
            print(f"{'ok ' if c['ok'] else 'FAIL'} {c['check']}: {c['detail']}")
    return 0 if all(c["ok"] for c in checks) else 1


# =========================
# SUPERVISOR
# =========================
def best_acceptance(project: pathlib.Path) -> int:
    """The highest acceptance score any run reached, from the event log."""
    best = 0
    p = project / ".forge" / "events.jsonl"
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if '"acceptance_progress"' in line:
                try:
                    best = max(best, int(json.loads(line).get("passed", 0)))
                except (ValueError, TypeError):
                    pass
    return best


def blocked_signature(project: pathlib.Path) -> str:
    """Which tasks blocked and on which errors, with the noise removed. Equal signatures mean a retry changed nothing."""
    lf = _lf()
    tasks = read_json(project / ".forge" / "tasks.json", {}).get("tasks") or []
    parts = sorted(f"{t['id']}:{lf.error_signature(t.get('last_error', ''))}" for t in tasks if t.get("status") == "blocked")
    return "|".join(parts)


def done_count(project: pathlib.Path) -> int:
    tasks = read_json(project / ".forge" / "tasks.json", {}).get("tasks") or []
    return sum(1 for t in tasks if t.get("status") == "done")


def decide(code: int, c: dict) -> tuple[str, str]:
    """Pure decision table from a run's exit code and the supervisor counters."""
    lf = _lf()
    if code == lf.EXIT_DONE:
        return "finish", "accepted"
    if code == lf.EXIT_BUDGET:
        return "finish", "budget used"
    if code == lf.EXIT_LOCKED:
        return "wait", "another run holds the lock"
    if code == lf.EXIT_BLOCKED:
        if c["unblocks"] < MAX_UNBLOCKS:
            return "restart_unblock", "blocked nodes get another ladder"
        if c.get("replans", 0) < MAX_REPLANS and c.get("hours_left", 0) >= 0.5:
            return "restart_replan", "retries ran out, the Architect re-plans the blocked part"
        return "finish", "blocked"
    if code == lf.EXIT_ACCEPT_FAIL:
        return ("restart_reset_fix", "acceptance gets new fix rounds") if c["accept_retries"] < MAX_ACCEPT_RETRIES else ("finish", "acceptance failed")
    return ("restart", f"crash or stall (exit {code})") if c["restarts"] < MAX_CRASH_RESTARTS else ("finish", "too many crashes")


def stalled(project: pathlib.Path, log: pathlib.Path, minutes: float, since: float = 0.0) -> bool:
    """No new log line and no new event for `minutes` (counted from `since` at the latest, the last wake): the run is stuck."""
    newest = max([p.stat().st_mtime for p in (log, project / ".forge" / "events.jsonl") if p.exists()] + [since or 0.0],
                 default=time.time())
    return time.time() - newest > minutes * 60


def top_progress(tasks: list[dict]) -> tuple[int, int]:
    """(complete, open) top-level tasks. A split task is complete when every task under it is done."""
    def complete(t):
        if t.get("status") == "done":
            return True
        if t.get("status") != "split":
            return False
        kids = [k for k in tasks if k["id"].startswith(t["id"] + ".")]
        return bool(kids) and all(k.get("status") in ("done", "split") for k in kids)
    top = [t for t in tasks if "." not in t["id"]]
    done = sum(1 for t in top if complete(t))
    return done, len(top) - done


def run_hours(project: pathlib.Path) -> float:
    """Hours the runs of this project really worked, from the event log."""
    total = 0.0
    p = project / ".forge" / "events.jsonl"
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if '"run_finished"' in line:
                try:
                    total += float(json.loads(line).get("minutes", 0)) / 60
                except (ValueError, TypeError):
                    pass
    return total


def extension_hours(tasks: list[dict], hours_worked: float, gained_tasks: int, gained_acc: int,
                    extensions: int) -> tuple[float, str]:
    """When the budget runs out: how many more hours to give, and why. 0 means stop."""
    done, left = top_progress(tasks)
    if not left:
        return 0.0, "no open task left"
    if extensions >= MAX_EXTENSIONS:
        return 0.0, f"already extended {extensions} times"
    if gained_tasks <= 0 and gained_acc <= 0:
        return 0.0, "the last budget finished no task and raised no acceptance test, so more time would be wasted"
    if done and hours_worked > 0:
        est = left * hours_worked / done * 1.15
        why = f"{done} top task(s) took {hours_worked:.1f} h, {left} left, so about {est:.1f} h"
    else:
        est = 6.0
        why = f"no top task complete yet, {left} left, a default of {est:.0f} h"
    return round(min(MAX_EXTEND_HOURS, max(1.0, est)), 2), why


def cmd_supervise(args) -> int:
    lf = _lf()
    project = pathlib.Path(args.dir).resolve()
    sup_path = project / ".forge" / "supervisor.json"
    sup = read_json(sup_path, {})
    awake = lf.awake  # the machine may sleep: only awake time counts against the budget
    wall = lambda t: t + (time.time() - awake())  # an awake-clock deadline as a wall-clock timestamp, for status and resume
    t0 = awake()
    deadline = t0 + args.hours * 3600
    sup.update({"pid": os.getpid(), "state": "running", "phase": "starting", "started": now_iso(), "deadline_ts": wall(deadline),
                "restarts": 0, "unblocks": 0, "replans": 0, "accept_retries": 0, "history": sup.get("history", [])[-30:]})
    write_json(sup_path, sup)

    def save(**kw):
        cur = read_json(sup_path, {})
        cur.update(sup)
        cur.update(kw)
        sup.update(kw)
        write_json(sup_path, cur)

    def note(text: str):
        sup["history"] = (sup.get("history") or [])[-30:] + [{"ts": now_iso(), "note": text}]
        lf.append_progress(project, f"Supervisor: {text}")
        print(f"[supervisor] {text}", flush=True)
        save()

    api = lf.DEFAULT_API
    # 1. Plan when there is no plan yet.
    tries = 0
    while not read_json(project / ".forge" / "tasks.json", {}).get("tasks") and awake() < deadline:
        tries += 1
        if tries > 3:
            note("plan failed 3 times, giving up")
            save(state="failed", phase="plan")
            return 1
        if not ensure_llm(api):
            save(phase="waiting_llm")
            time.sleep(60)
            continue
        save(phase="planning")
        rc = subprocess.run([sys.executable, str(LF_PATH), "plan", "--dir", str(project), "--idea", str(project / "IDEA.md")],
                            cwd=str(project), stdout=(project / ".forge" / "plan.log").open("ab"), stderr=subprocess.STDOUT).returncode
        if rc != 0:
            note(f"plan attempt {tries} failed (exit {rc}), retrying")
            time.sleep(30)

    # 2. Run, watch, decide.
    n = 0
    # A resumed project may hold blocked nodes from an earlier run: give them a fresh ladder on the first run.
    replan_next = False
    unblock_next = any(t.get("status") == "blocked" for t in read_json(project / ".forge" / "tasks.json", {}).get("tasks") or [])
    win_done, win_acc = done_count(project), best_acceptance(project)
    sup.setdefault("extensions", 0)

    def extend() -> bool:
        """The budget ran out: look at the work left and the pace so far, and add time while the run moves."""
        nonlocal deadline, win_done, win_acc
        tasks = read_json(project / ".forge" / "tasks.json", {}).get("tasks") or []
        hours, why = extension_hours(tasks, run_hours(project), done_count(project) - win_done,
                                     best_acceptance(project) - win_acc, sup.get("extensions", 0))
        if args.no_extend or hours <= 0:
            note(f"budget used, no extension: {'turned off' if args.no_extend else why}")
            return False
        sup["extensions"] = sup.get("extensions", 0) + 1
        deadline = awake() + hours * 3600
        win_done, win_acc = done_count(project), best_acceptance(project)
        lf.log_event(project, "budget_extended", {"hours": hours, "why": why, "n": sup["extensions"]})
        note(f"budget used, extended by {hours} h ({sup['extensions']}/{MAX_EXTENSIONS}): {why}")
        save(deadline_ts=wall(deadline))
        return True

    while awake() < deadline or extend():
        if not ensure_llm(api):
            save(phase="waiting_llm")
            time.sleep(60)
            continue
        n += 1
        hours_left = max(0.05, (deadline - awake()) / 3600)
        cmd = [sys.executable, str(LF_PATH), "run", "--dir", str(project), "--hours", f"{hours_left:.2f}"]
        if args.continuous:
            cmd.append("--continuous")
        if unblock_next:
            cmd.append("--unblock")
        if replan_next:
            cmd.append("--replan")
        log = project / ".forge" / f"run-sup-{n:02d}.log"
        done_before, acc_before = done_count(project), best_acceptance(project)
        with log.open("ab") as fh:
            child = subprocess.Popen(cmd, cwd=str(project), stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     start_new_session=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})
        save(phase="running", child_pid=child.pid, run_log=log.name)
        unblock_next = replan_next = False
        slept, woke = lf.slept_s(), 0.0
        while child.poll() is None:
            time.sleep(20)
            if lf.slept_s() - slept > 60:  # the machine slept: the budget did not run, and a quiet log is no stall
                lf.log_event(project, "machine_slept", {"minutes": round((lf.slept_s() - slept) / 60, 1)})
                note(f"the machine slept {round((lf.slept_s() - slept) / 60)} min, the budget moves by the same time")
                slept, woke = lf.slept_s(), time.time()
                save(deadline_ts=wall(deadline))
            if stalled(project, log, args.stall_minutes, since=woke):
                note(f"run {n} stalled for {args.stall_minutes:.0f} min, restarting it")
                kill_group(child.pid, signal.SIGKILL)
            elif awake() > deadline + 300:
                kill_group(child.pid)
        code = child.wait()
        if code == lf.EXIT_BLOCKED:
            sig = blocked_signature(project)
            if sig and sig == sup.get("blocked_sig") and sup["unblocks"] < MAX_UNBLOCKS and done_count(project) == done_before:
                # The same tasks blocked on the same errors again: another identical ladder would spend hours for nothing.
                note(f"run {n} blocked on the same errors as before, so it skips the retry and goes to a re-plan")
                sup["unblocks"] = MAX_UNBLOCKS
            sup["blocked_sig"] = sig
        if code == lf.EXIT_BLOCKED and done_count(project) > done_before and sup["unblocks"]:
            note(f"run {n} finished {done_count(project) - done_before} task(s) before it blocked, so the retry count starts again")
            sup["unblocks"] = 0
        crashed = code not in (lf.EXIT_DONE, lf.EXIT_BUDGET, lf.EXIT_BLOCKED, lf.EXIT_ACCEPT_FAIL, lf.EXIT_LOCKED)
        if crashed and done_count(project) > done_before and sup.get("restarts"):
            # A run that finished tasks before it crashed made progress: the crash budget is for runs that do not.
            note(f"run {n} finished {done_count(project) - done_before} task(s) before it ended, so the crash count starts again")
            sup["restarts"] = 0
        sup["hours_left"] = round(max(0.0, (deadline - awake()) / 3600), 2)
        if code == lf.EXIT_ACCEPT_FAIL and best_acceptance(project) > acc_before and sup.get("accept_retries"):
            note(f"run {n} raised the acceptance score to {best_acceptance(project)}, so the fix retry count starts again")
            sup["accept_retries"] = 0
        action, why = decide(code, sup)
        save(last_exit=code, last_decision=f"{action}: {why}")
        if action == "finish" and code == lf.EXIT_BUDGET and extend():
            continue
        if action == "finish":
            note(f"finished: {why}")
            save(state="finished", phase="done" if code == 0 else why, child_pid=None)
            return 0
        if action == "wait":
            time.sleep(60)
        elif action == "restart_unblock":
            sup["unblocks"] += 1
            unblock_next = True
            note(f"run {n} ended with blocked nodes, retrying them ({sup['unblocks']}/{MAX_UNBLOCKS})")
        elif action == "restart_replan":
            sup["replans"] = sup.get("replans", 0) + 1
            sup["unblocks"] = 0
            replan_next = True
            note(f"run {n} ended blocked after every retry, the Architect re-plans it ({sup['replans']}/{MAX_REPLANS})")
        elif action == "restart_reset_fix":
            sup["accept_retries"] += 1
            state = lf.load_tasks(project)
            state["fix_round"] = 0
            lf.save_tasks(project, state)
            note("acceptance failed after its fix rounds, granting a new set")
        else:
            sup["restarts"] += 1
            wait_s = min(600, BACKOFF_BASE * 2 ** (sup["restarts"] - 1))
            note(f"run {n} {why}, restart {sup['restarts']}/{MAX_CRASH_RESTARTS} in {wait_s}s")
            time.sleep(wait_s)
    note("time budget used")
    save(state="finished", phase="budget", child_pid=None)
    return 0


# =========================
# BENCH: the same ideas on several stacks, so every pipeline change can be measured
# =========================
BENCH_IDEAS = HERE / "bench" / "ideas"


def bench_metrics(project: pathlib.Path, minutes: float) -> dict:
    lf = _lf()
    evs = []
    p = project / ".forge" / "events.jsonl"
    if p.exists():
        for l in p.read_text(encoding="utf-8").splitlines():
            try:
                evs.append(json.loads(l))
            except json.JSONDecodeError:
                pass
    tasks = read_json(project / ".forge" / "tasks.json", {}).get("tasks", [])
    acc = [e for e in evs if e.get("event") == "acceptance"]
    prog = [e for e in evs if e.get("event") == "acceptance_progress"]
    diag: dict[str, int] = {}
    for e in evs:
        if e.get("event") == "task_diagnosed":
            diag[e.get("kind", "?")] = diag.get(e.get("kind", "?"), 0) + 1
    leaves = [t for t in tasks if t.get("status") != "split"]
    return {
        "accepted": bool(acc and acc[-1].get("ok")),
        "acceptance_passed": prog[-1]["passed"] if prog else None,
        "acceptance_total": prog[-1]["total"] if prog else None,
        "minutes": round(minutes, 1),
        "leaves": len(leaves),
        "done": sum(1 for t in leaves if t.get("status") == "done"),
        "blocked": sum(1 for t in leaves if t.get("status") == "blocked"),
        "splits": sum(1 for e in evs if e.get("event") == "task_split"),
        "attempts": sum(t.get("attempts", 0) for t in leaves),
        "gate_failed": sum(1 for e in evs if e.get("event") == "gate_failed"),
        "spec_rounds": sum(1 for e in evs if e.get("event") == "spec_reviewed"),
        "lessons": sum(1 for e in evs if e.get("event") == "lesson_learned"),
        "diagnoses": diag,
    }


def print_bench(rows: list[dict]):
    print(f"{'idea':<18}{'stack':<8}{'ok':<5}{'accept':<9}{'done':<8}{'blocked':<8}{'splits':<7}{'att':<5}{'min':<7}")
    for r in rows:
        acc = f"{r['acceptance_passed']}/{r['acceptance_total']}" if r.get("acceptance_total") else "-"
        print(f"{r['idea']:<18}{r['stack']:<8}{'yes' if r['accepted'] else 'no':<5}{acc:<9}{str(r['done'])+'/'+str(r['leaves']):<8}"
              f"{r['blocked']:<8}{r['splits']:<7}{r['attempts']:<5}{r['minutes']:<7}")


def cmd_bench(args) -> int:
    lf = _lf()
    out_dir = pathlib.Path(os.environ.get("FORGE_HOME", pathlib.Path.home() / ".local-forge")) / "bench"
    results = out_dir / "results.jsonl"
    if args.report:
        rows = [json.loads(l) for l in results.read_text().splitlines()] if results.exists() else []
        last = rows[-1]["run"] if rows else None
        print_bench([r for r in rows if r["run"] == (args.run or last)])
        return 0
    ideas = sorted(pathlib.Path(args.ideas).glob("*.md"))[: args.limit or None]
    stacks = [s.strip() for s in args.stacks.split(",") if s.strip()]
    run_id = time.strftime("%Y%m%d-%H%M%S")
    git_rev = lf.run_sh("git rev-parse --short HEAD", HERE)[1].strip()
    rows = []
    for idea in ideas:
        for stack in stacks:
            project = out_dir / run_id / f"{idea.stem}-{stack}"
            project.mkdir(parents=True, exist_ok=True)
            (project / "IDEA.md").write_text(idea.read_text(encoding="utf-8"), encoding="utf-8")
            lf.ensure_git(project)
            lf.save_stack(project, stack)
            print(f"[bench] {idea.stem} on {stack} ({args.hours} h budget)...", flush=True)
            t0 = time.time()
            subprocess.run([sys.executable, str(LF_PATH), "supervise", "--dir", str(project), "--hours", str(args.hours),
                            "--no-extend"],
                           cwd=str(project), stdout=(project / ".forge" / "supervisor.log").open("ab"), stderr=subprocess.STDOUT)
            row = {"run": run_id, "pipeline": git_rev, "idea": idea.stem, "stack": stack, "dir": str(project),
                   **bench_metrics(project, (time.time() - t0) / 60)}
            rows.append(row)
            with results.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            print_bench([row])
    print("\n== bench", run_id, "pipeline", git_rev, "==")
    print_bench(rows)
    return 0


def add_commands(sub):
    import forge_setup
    forge_setup.add_parser(sub)

    p = sub.add_parser("start", help="One prompt: intake, doctor, project folder, dashboard and supervisor")
    p.add_argument("prompt", nargs="*")
    p.add_argument("--prompt-file", help="Read the prompt from a file, or '-' for stdin (safe for long, multi-line ideas)")
    p.add_argument("--here", action="store_true", help="Build in the current git repo (empty branch) instead of a new folder")
    p.add_argument("--force", action="store_true", help="With --here: allow a folder that already has files")
    p.add_argument("--root", default=str(PROJECTS_ROOT), help="Folder for new projects (default: ~/src)")
    p.add_argument("--dry-run", action="store_true", help="Only intake and doctor; create nothing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(auto_handler=cmd_start)

    p = sub.add_parser("ps", help="List projects with state, progress and dashboard")
    p.add_argument("--json", action="store_true")
    p.set_defaults(auto_handler=cmd_ps)

    p = sub.add_parser("stop", help="Stop a project's supervisor, run and dashboard")
    p.add_argument("project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(auto_handler=cmd_stop)

    p = sub.add_parser("resume", help="Restart a stopped or dead project with its remaining budget")
    p.add_argument("project")
    p.add_argument("--hours", type=float, help="Give it this many hours from now (for a run whose budget is used)")
    p.set_defaults(auto_handler=cmd_resume)

    p = sub.add_parser("doctor", help="Check LLM server, toolchain, git and disk")
    p.add_argument("--stack", default="generic")
    p.add_argument("--json", action="store_true")
    p.set_defaults(auto_handler=cmd_doctor)

    p = sub.add_parser("bench", help="Run the bench ideas on several stacks and score the pipeline")
    p.add_argument("--stacks", default="go,node,python")
    p.add_argument("--ideas", default=str(BENCH_IDEAS))
    p.add_argument("--hours", type=float, default=2.0, help="Budget per idea and stack (default: 2)")
    p.add_argument("--limit", type=int, default=0, help="Only the first N ideas")
    p.add_argument("--report", action="store_true", help="Print the table of the last bench run (or --run ID)")
    p.add_argument("--run", default=None)
    p.set_defaults(auto_handler=cmd_bench)

    p = sub.add_parser("supervise", help="(internal) own a project for its whole budget")
    p.add_argument("--dir", required=True)
    p.add_argument("--hours", type=float, default=DEFAULT_HOURS)
    p.add_argument("--continuous", action="store_true")
    p.add_argument("--no-extend", action="store_true", help="stop when the budget is used, even with work left")
    p.add_argument("--stall-minutes", type=float, default=STALL_MINUTES)
    p.set_defaults(auto_handler=cmd_supervise)
