#!/usr/bin/env python3
"""
forge_metrics: derived metrics for a local-forge run.

Pure functions over local state: tasks.json, events.jsonl, the newest run log.
Nothing here touches the LLM or the project files.
"""

import datetime as dt
import json
import pathlib
import re

UTC = dt.timezone.utc
TOKEN_LINE = re.compile(r"\[worker:(?P<id>[^\]]+)\] turn=(?P<turn>\d+) dt=(?P<dt>[\d.]+)s tcs=(?P<tcs>\d+) in=(?P<tin>\d+) out=(?P<tout>\d+)")
VERIFY_LINE = re.compile(r"\[verify:(?P<id>[^\]]+)\] cmd=.*-> (?P<res>PASS|FAIL)")
ATTEMPT_FAIL = re.compile(r"\[forge\] (?P<id>\S+) attempt (?P<n>\d+) failed verification")
EARLY_STOP = re.compile(r"verify passed after turn (?P<turn>\d+), stopping early")


def parse_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def load_events(root: pathlib.Path) -> list[dict]:
    p = root / ".forge" / "events.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def node_timeline(events: list[dict], now: float) -> list[dict]:
    """One bar per node attempt-window: start (task_started) to end (done / blocked / split)."""
    starts: dict[str, float] = {}
    bars: dict[str, dict] = {}
    for e in events:
        ts = parse_ts(e.get("ts"))
        if ts is None:
            continue
        nid = e.get("id") or e.get("parent")
        ev = e.get("event")
        if ev == "task_started":
            starts[nid] = ts
            bars[nid] = {"id": nid, "start": ts, "end": None, "status": "in_progress", "title": e.get("title", ""), "depth": e.get("depth", 0)}
        elif ev in ("task_done", "task_blocked", "task_split", "task_rewritten") and nid in bars:
            b = bars[nid]
            b["end"] = ts
            b["status"] = {"task_done": "done", "task_blocked": "blocked", "task_split": "split", "task_rewritten": "pending"}[ev]
    for b in bars.values():
        if b["status"] == "in_progress":
            b["end"] = now
        b["seconds"] = round((b["end"] or now) - b["start"], 1)
    return list(bars.values())


def throughput(timeline: list[dict], now: float) -> dict:
    done = [b for b in timeline if b["status"] == "done"]
    last_hour = [b for b in done if b["end"] and now - b["end"] <= 3600]
    recent = sorted(done, key=lambda b: b["end"] or 0)[-5:]
    avg_recent = round(sum(b["seconds"] for b in recent) / len(recent), 1) if recent else None
    return {
        "done_total": len(done),
        "done_last_hour": len(last_hour),
        "avg_node_seconds_recent5": avg_recent,
        "nodes_per_hour": round(len(last_hour), 1),
    }


def eta(remaining_leaves: int, avg_seconds: float | None) -> dict:
    if not avg_seconds or remaining_leaves <= 0:
        return {"remaining": remaining_leaves, "eta_seconds": None}
    # Lower bound uses recent average. Upper bound assumes one in three nodes needs a repair or split.
    lo = remaining_leaves * avg_seconds
    hi = lo * 1.33
    return {"remaining": remaining_leaves, "eta_seconds": round(lo), "eta_high_seconds": round(hi)}


def pipeline_signals(events: list[dict]) -> dict:
    """Signals from the newer pipeline stages: failure diagnosis, project gate, acceptance rounds."""
    diag: dict[str, int] = {}
    acceptance, gate_failed, fixes = [], 0, 0
    progress, spec_reviews, lessons, qa_tests, qa_revisions = [], [], [], 0, 0
    for e in events:
        ev = e.get("event")
        if ev == "task_diagnosed":
            k = e.get("kind", "logic")
            diag[k] = diag.get(k, 0) + 1
        elif ev == "gate_failed":
            gate_failed += 1
        elif ev == "acceptance":
            acceptance.append({"ts": e.get("ts"), "ok": bool(e.get("ok")), "round": e.get("round", 0)})
        elif ev == "fix_planned":
            fixes += e.get("count", 0)
        elif ev == "acceptance_progress":
            progress.append({"ts": e.get("ts"), "id": e.get("id"), "passed": e.get("passed", 0), "total": e.get("total", 0)})
        elif ev == "spec_reviewed":
            spec_reviews.append(e.get("issues", 0))
        elif ev == "acceptance_written":
            qa_tests = e.get("tests", 0)
        elif ev == "lesson_learned":
            lessons.append(e.get("lesson", ""))
        elif ev == "acceptance_tests_revised":
            qa_revisions += 1
    return {"diagnoses": dict(sorted(diag.items(), key=lambda kv: -kv[1])), "gate_failed": gate_failed,
            "acceptance": acceptance, "fix_tasks": fixes, "acceptance_progress": progress, "spec_reviews": spec_reviews,
            "qa_tests": qa_tests, "lessons": lessons, "qa_revisions": qa_revisions}


def event_counts(events: list[dict]) -> dict:
    c = {"started": 0, "done": 0, "blocked": 0, "split": 0, "rewritten": 0, "verify_repaired": 0, "plan": 0}
    for e in events:
        ev = e.get("event")
        if ev == "task_started":
            c["started"] += 1
        elif ev == "task_done":
            c["done"] += 1
        elif ev == "task_blocked":
            c["blocked"] += 1
        elif ev == "task_split":
            c["split"] += 1
        elif ev == "task_rewritten":
            c["rewritten"] += 1
        elif ev == "verify_repaired":
            c["verify_repaired"] += 1
        elif ev == "plan_created":
            c["plan"] += 1
    return c


def attempt_histogram(tasks: list[dict]) -> dict:
    h: dict[str, int] = {}
    for t in tasks:
        if t.get("status") == "split":
            continue
        k = str(t.get("attempts", 0))
        h[k] = h.get(k, 0) + 1
    return dict(sorted(h.items()))


def depth_histogram(tasks: list[dict]) -> dict:
    h: dict[str, int] = {}
    for t in tasks:
        k = str(t.get("depth", 0))
        h[k] = h.get(k, 0) + 1
    return dict(sorted(h.items()))


def run_log_series(path: pathlib.Path | None, limit: int = 240) -> dict:
    """Per-turn series from the newest run log: LLM latency, prompt size, output tokens, and verify results."""
    out = {"turn_dt": [], "prompt_tok": [], "out_tok": [], "tok_s": [], "verify": [], "attempt_fail": 0,
           "last_verify_output": "", "nodes_seen": [], "early_stops": 0, "early_stop_turns": []}
    if not path or not path.exists():
        return out
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    seen = []
    capture = False
    cap_buf: list[str] = []
    for line in lines:
        m = TOKEN_LINE.search(line)
        if m:
            d = m.groupdict()
            dtv = float(d["dt"])
            out["turn_dt"].append(dtv)
            out["prompt_tok"].append(int(d["tin"]))
            out["out_tok"].append(int(d["tout"]))
            out["tok_s"].append(round(int(d["tout"]) / dtv, 1) if dtv else 0)
            if d["id"] not in seen:
                seen.append(d["id"])
            continue
        v = VERIFY_LINE.search(line)
        if v:
            out["verify"].append(1 if v.group("res") == "PASS" else 0)
            capture = False
            if v.group("res") == "FAIL":
                cap_buf = []
            continue
        if "last output:" in line:
            capture = True
            cap_buf = []
            continue
        if capture:
            if line.startswith("[") or line.startswith("  [worker"):
                out["last_verify_output"] = "\n".join(cap_buf[-8:])
                capture = False
            else:
                cap_buf.append(line.strip())
        if ATTEMPT_FAIL.search(line):
            out["attempt_fail"] += 1
        es = EARLY_STOP.search(line)
        if es:
            out["early_stops"] += 1
            out["early_stop_turns"].append(int(es.group("turn")))
    for k in ("turn_dt", "prompt_tok", "out_tok", "tok_s", "verify"):
        out[k] = out[k][-limit:]
    out["nodes_seen"] = seen[-12:]
    return out


def compute(root: pathlib.Path, tasks: list[dict], run_log: pathlib.Path | None, now: float | None = None) -> dict:
    now = now or dt.datetime.now(UTC).timestamp()
    events = load_events(root)
    timeline = node_timeline(events, now)
    tp = throughput(timeline, now)
    leaves = [t for t in tasks if t.get("status") != "split"]
    remaining = sum(1 for t in leaves if t.get("status") in ("pending", "in_progress"))
    series = run_log_series(run_log)
    verify_pass = sum(series["verify"])
    verify_total = len(series["verify"])
    return {
        "timeline": timeline,
        "throughput": tp,
        "eta": eta(remaining, tp["avg_node_seconds_recent5"]),
        "events": event_counts(events),
        "pipeline": pipeline_signals(events),
        "attempts_hist": attempt_histogram(tasks),
        "depth_hist": depth_histogram(tasks),
        "series": series,
        "verify_pass_rate": round(100 * verify_pass / verify_total, 1) if verify_total else None,
        "verify_total": verify_total,
        "session_seconds": round(now - timeline[0]["start"]) if timeline else 0,
    }
