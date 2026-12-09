#!/usr/bin/env python3
"""A/B bench for worker settings: replay real tasks of a forge project from the commit where each one started.

    python3 forge_ab.py --project ~/src/dealerline-5 --tasks T3.1,T5.1.2 --configs base,edit,nothink --attempts 2

Every (task, config) pair runs in a fresh git worktree at the task's start commit. A pair passes when the task's
original verify command and the project gate both pass. The report has pass rate, wall time, LLM time and tokens.
Results go to <project>/.forge/ab/results.jsonl, one line per pair, so an interrupted bench keeps what it measured.
"""
import argparse
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import local_forge as lf  # noqa: E402

KNOBS = ("EDIT", "NOTHINK", "STACK_VERIFY", "TRIM")
CONFIGS = {
    "base": {},
    "edit": {"EDIT": "1"},
    "nothink": {"NOTHINK": "1"},
    "verify": {"STACK_VERIFY": "1"},
    "trim": {"TRIM": "1"},
    "all": {"EDIT": "1", "NOTHINK": "1", "STACK_VERIFY": "1", "TRIM": "1"},
}


def sh(cmd, cwd, timeout=600):
    p = subprocess.run(cmd, shell=True, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


def start_commit(project: pathlib.Path, task_id: str) -> str:
    started = None
    for line in (project / ".forge" / "events.jsonl").read_text().splitlines():
        e = json.loads(line)
        if e.get("event") == "task_started" and e.get("id") == task_id:
            started = e["ts"]
            break
    if not started:
        raise SystemExit(f"{task_id}: no task_started event")
    _, out = sh(f'git rev-list -1 --before="{started}" HEAD', project)
    return out.strip()


def replay(project, task, commit, config, attempts, model, api, work):
    name = f"{task['id']}-{config}"
    wt = work / name
    sh(f"git worktree remove --force {wt}", project)
    rc, out = sh(f"git worktree add -f --detach {wt} {commit}", project)
    if rc:
        return {"task": task["id"], "config": config, "error": out[-300:]}
    for k in KNOBS:
        os.environ[f"FORGE_{k}"] = CONFIGS[config].get(k, "0")
    t = {k: v for k, v in task.items() if k not in ("investigation", "investigation_targets", "last_err", "spent_s")}
    t.update(attempts=0, status="in_progress", verify_repaired=False)
    original_verify = task.get("verify_cmd") or ""
    stats0 = dict(lf.LLM_STATS)
    t0 = time.time()
    passed, err, tries = False, "", 0
    stack = lf.resolve_stack(wt)
    base_ok, _ = lf.run_gate(wt, stack)  # a gate already red at the start commit is not the task's to fix
    for tries in range(1, attempts + 1):
        ok, err = lf.execute_worker_node(wt, api, model, t, prior_error=err)
        vrc, vout = sh(lf.localize_cmd(original_verify, wt), wt, timeout=300) if original_verify else (0, "")
        gok, gout = lf.run_gate(wt, stack)
        passed = vrc == 0 and (gok or not base_ok)
        if passed:
            break
        err = (err if not ok else "") or (vout if vrc else gout)
    stats = {k: round(lf.LLM_STATS[k] - stats0[k], 1) for k in lf.LLM_STATS}
    sh(f"git worktree remove --force {wt}", project)
    return {"task": task["id"], "config": config, "passed": passed, "tries": tries, "gate_red_at_start": not base_ok,
            "wall_s": round(time.time() - t0), **{f"llm_{k}": v for k, v in stats.items()}}


def report(rows):
    by = {}
    for r in rows:
        if "error" in r:
            continue
        by.setdefault(r["config"], []).append(r)
    print(f"{'config':10} {'pass':>6} {'tries':>6} {'wall min':>9} {'llm min':>8} {'out tok':>9} {'think':>8} {'prompt k':>9}")
    for c, rs in by.items():
        n = len(rs)
        s = lambda k: sum(r[k] for r in rs)
        print(f"{c:10} {sum(r['passed'] for r in rs):>3}/{n:<2} {s('tries') / n:>6.1f} {s('wall_s') / 60 / n:>9.1f} "
              f"{s('llm_seconds') / 60 / n:>8.1f} {s('llm_out') / n:>9.0f} {s('llm_reasoning') / n:>8.0f} {s('llm_prompt') / 1000 / n:>9.0f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--tasks", required=True)
    ap.add_argument("--configs", default="base,edit,nothink,verify,trim")
    ap.add_argument("--attempts", type=int, default=2)
    ap.add_argument("--model", default=lf.DEFAULT_MODEL)
    ap.add_argument("--api", default=lf.DEFAULT_API)
    ap.add_argument("--label", default="", help="suffix for the config name in results, e.g. the model")
    ap.add_argument("--report", action="store_true", help="only print the report of results so far")
    a = ap.parse_args()
    project = pathlib.Path(a.project).expanduser().resolve()
    out = project / ".forge" / "ab" / "results.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.loads(l) for l in out.read_text().splitlines()] if out.exists() else []
    if a.report:
        report(rows)
        return
    tasks = {t["id"]: t for t in json.loads((project / ".forge" / "tasks.json").read_text())["tasks"]}
    work = pathlib.Path(os.environ.get("TMPDIR", "/tmp")) / "forge-ab"
    work.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("CARGO_TARGET_DIR", str(work / "target"))
    seen = {(r["task"], r["config"]) for r in rows if "error" not in r}
    for tid in a.tasks.split(","):  # task-major: a partial bench still compares every config on the same tasks
        for config in a.configs.split(","):
            name = f"{config}@{a.label}" if a.label else config
            if (tid, name) in seen:
                continue
            print(f"[ab] {dt.datetime.now():%H:%M} {tid} / {name}", flush=True)
            try:
                r = replay(project, tasks[tid], start_commit(project, tid), config, a.attempts, a.model, a.api, work)
            except Exception as ex:  # one broken pair must not end the bench; the error is a finding too
                import traceback
                r = {"task": tid, "config": config, "error": traceback.format_exc()[-600:]}
                sh(f"git worktree prune", project)
            print(f"[ab] -> {r}", flush=True)
            r["config"] = name
            rows.append(r)
            with out.open("a") as fh:
                fh.write(json.dumps(r) + "\n")
    report(rows)


if __name__ == "__main__":
    main()
