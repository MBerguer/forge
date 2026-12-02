#!/usr/bin/env python3
"""
forge-telemetry: live view of a local-forge run.

Reads only local state (.forge/tasks.json, .forge/events.jsonl, the newest .forge/run-*.log)
and local process stats (ps, vm_stat). Writes a self-refreshing HTML page and prints a text summary.

Usage:
  forge_telemetry.py --dir /path/to/project                 # one-shot text summary
  forge_telemetry.py --dir /path/to/project --html out.html  # write HTML once
  forge_telemetry.py --dir /path/to/project --html out.html --watch 10  # regenerate every 10s
"""

import argparse
import datetime as dt
import html
import json
import os
import pathlib
import re
import sys
import subprocess
import time

TOKEN_LINE = re.compile(r"\[worker:(?P<id>[^\]]+)\] turn=(?P<turn>\d+) dt=(?P<dt>[\d.]+)s tcs=(?P<tcs>\d+) in=(?P<tin>\d+) out=(?P<tout>\d+)")
VERIFY_LINE = re.compile(r"\[verify:(?P<id>[^\]]+)\] cmd=.*-> (?P<res>PASS|FAIL)")


def sh(cmd: str) -> str:
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return ""


def pid_stats(pid: int) -> dict | None:
    row = sh(f"ps -o pid=,pcpu=,rss=,etime= -p {int(pid)}").split()
    if len(row) < 4:
        return None
    return {"pid": int(row[0]), "cpu": float(row[1]), "rss_mb": round(int(row[2]) / 1024, 1), "etime": row[3]}


def forge_run_proc(root: pathlib.Path) -> dict | None:
    """The run that holds this project's lock. Works for any launcher (CLI, supervisor) and per project."""
    try:
        pid = int((root / ".forge" / "forge.lock").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    if "forge" not in sh(f"ps -o command= -p {pid}"):
        return None
    return pid_stats(pid)


def proc_stats(pattern: str) -> dict | None:
    """First process whose full command line matches pattern, with CPU %, RSS MB and elapsed time."""
    out = sh(f"pgrep -f {subprocess.list2cmdline([pattern])} | head -1").strip()
    if not out:
        return None
    pid = out.splitlines()[0]
    row = sh(f"ps -o pid=,pcpu=,rss=,etime= -p {pid}").split()
    if len(row) < 4:
        return None
    return {"pid": int(row[0]), "cpu": float(row[1]), "rss_mb": round(int(row[2]) / 1024, 1), "etime": row[3]}


def _linux_mem() -> tuple[int, int] | None:
    try:
        info = dict(re.findall(r"^(\w+):\s+(\d+) kB", pathlib.Path("/proc/meminfo").read_text(), re.M))
    except OSError:
        return None
    total = int(info.get("MemTotal", 0)) * 1024
    return total, total - int(info.get("MemAvailable", 0)) * 1024


def system_stats() -> dict:
    lin = _linux_mem() if sys.platform.startswith("linux") else None
    if lin:
        mem_total, used = lin
    else:
        mem_total = int(sh("sysctl -n hw.memsize").strip() or 0)
        vm = sh("vm_stat")
        page = 16384
        m = re.search(r"page size of (\d+) bytes", vm)
        if m:
            page = int(m.group(1))
        pages = {k: int(v) for k, v in re.findall(r"Pages (free|active|inactive|wired down|speculative):\s+(\d+)", vm)}
        used = (pages.get("active", 0) + pages.get("wired down", 0)) * page
    try:
        load = os.getloadavg()
    except OSError:
        load = (0, 0, 0)
    disk = sh("df -h / | tail -1").split()
    return {
        "mem_total_gb": round(mem_total / 1e9, 1),
        "mem_used_gb": round(used / 1e9, 1),
        "load": [round(x, 2) for x in load],
        "ncpu": os.cpu_count(),
        "disk_use": disk[4] if len(disk) >= 5 else "?",
    }


def latest_run_log(root: pathlib.Path) -> pathlib.Path | None:
    logs = sorted((root / ".forge").glob("run-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return logs[0] if logs else None


def parse_run_log(path: pathlib.Path | None) -> dict:
    stats = {"turns": 0, "tokens_in": 0, "tokens_out": 0, "llm_seconds": 0.0,
             "verify_pass": 0, "verify_fail": 0, "per_node": {}, "last_lines": []}
    if not path:
        return stats
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    for line in lines:
        m = TOKEN_LINE.search(line)
        if m:
            d = m.groupdict()
            stats["turns"] += 1
            stats["tokens_in"] += int(d["tin"])
            stats["tokens_out"] += int(d["tout"])
            stats["llm_seconds"] += float(d["dt"])
            node = stats["per_node"].setdefault(d["id"], {"turns": 0, "out": 0})
            node["turns"] += 1
            node["out"] += int(d["tout"])
            continue
        v = VERIFY_LINE.search(line)
        if v:
            if v.group("res") == "PASS":
                stats["verify_pass"] += 1
            else:
                stats["verify_fail"] += 1
    for line in reversed(lines[-40:]):
        m = re.search(r"Run finished in ([\d.]+) min", line)
        if m:
            stats["finished_min"] = float(m.group(1))
            break
    stats["accepted"] = any("completed and accepted" in l for l in lines[-40:])
    stats["last_lines"] = [l for l in lines if l.strip()][-6:]
    stats["log_name"] = path.name
    stats["log_mtime"] = dt.datetime.fromtimestamp(path.stat().st_mtime).strftime("%H:%M:%S")
    return stats


def read_tasks(root: pathlib.Path) -> list[dict]:
    p = root / ".forge" / "tasks.json"
    if not p.exists():
        return []
    data = json.loads(p.read_text(encoding="utf-8"))
    return data.get("tasks", [])


def read_events(root: pathlib.Path, n: int = 12) -> list[dict]:
    p = root / ".forge" / "events.jsonl"
    if not p.exists():
        return []
    lines = p.read_text(encoding="utf-8").splitlines()[-n:]
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except json.JSONDecodeError:
            pass
    return out


def pipeline_state(root: pathlib.Path) -> dict:
    """Stack, smoke command and fix round, as saved by local-forge."""
    fd = root / ".forge"
    def _load(name):
        try:
            return json.loads((fd / name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    return {
        "stack": _load("stack.json").get("stack"),
        "smoke_cmd": _load("gate.json").get("smoke_cmd", ""),
        "fix_round": _load("tasks.json").get("fix_round", 0),
        "milestone": _load("tasks.json").get("milestone", 1),
        "supervisor": {k: _load("supervisor.json").get(k) for k in ("state", "phase", "restarts", "unblocks", "last_decision", "deadline_ts")},
    }


def build_snapshot(root: pathlib.Path) -> dict:
    tasks = read_tasks(root)
    # Leaf nodes are the work. Split parents are structure, not work.
    leaves = [t for t in tasks if t.get("status") != "split"]
    counts = {}
    for t in leaves:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    total_leaves = len(leaves)
    done = counts.get("done", 0)
    events = read_events(root)
    run_log = latest_run_log(root)
    run = parse_run_log(run_log)
    forge = forge_run_proc(root)
    llama = proc_stats("llama-server")
    done_events = [e for e in events if e.get("event") == "task_done"]
    return {
        "ts": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "project": str(root),
        "counts": counts,
        "total_leaves": total_leaves,
        "done": done,
        "pct": round(100 * done / total_leaves, 1) if total_leaves else 0,
        "nodes": [{"id": t["id"], "status": t["status"], "attempts": t.get("attempts", 0),
                   "max_attempts": t.get("max_attempts", 3),
                   "depth": t.get("depth", 0), "title": t.get("title", ""),
                   "description": (t.get("description") or "")[:600],
                   "depends_on": t.get("depends_on") or [], "files_owned": t.get("files_owned") or [],
                   "verify_cmd": t.get("verify_cmd", ""), "diagnosis": t.get("last_diagnosis"),
                   "last_error": (t.get("last_error") or "")[-600:],
                   "repaired": bool(t.get("verify_repaired")), "rewritten": bool(t.get("rewritten"))}
                  for t in tasks],
        "pipeline": pipeline_state(root),
        "events": events,
        "recent_done": len(done_events),
        "run": run,
        "forge_proc": forge,
        # running: forge alive. finished: log has the closing line. stopped: no process and no closing line.
        "run_state": ("running" if forge else "finished" if run.get("finished_min") is not None
                      else "stopped" if run.get("turns") else "idle"),
        "llama_proc": llama,
        "system": system_stats(),
    }


def render_text(s: dict) -> str:
    lines = [f"=== forge telemetry {s['ts']} ({s['project']}) ==="]
    c = s["counts"]
    lines.append(f"Progress: {s['done']}/{s['total_leaves']} leaf tasks done ({s['pct']}%) | "
                 + " ".join(f"{k}={v}" for k, v in sorted(c.items())))
    fp = s["forge_proc"]
    lp = s["llama_proc"]
    lines.append(f"forge proc: {('pid %d cpu %.1f%% rss %.0fMB up %s' % (fp['pid'], fp['cpu'], fp['rss_mb'], fp['etime'])) if fp else 'NOT RUNNING'}")
    lines.append(f"llama-server: {('cpu %.1f%% rss %.0fMB up %s' % (lp['cpu'], lp['rss_mb'], lp['etime'])) if lp else 'not found'}")
    sy = s["system"]
    lines.append(f"system: mem {sy['mem_used_gb']}/{sy['mem_total_gb']} GB | load {sy['load']} on {sy['ncpu']} cores | disk {sy['disk_use']}")
    r = s["run"]
    tps = round(r["tokens_out"] / r["llm_seconds"], 1) if r["llm_seconds"] else 0
    lines.append(f"LLM: {r['turns']} turns | in {r['tokens_in']} out {r['tokens_out']} tok | {tps} out tok/s | verify pass {r['verify_pass']} fail {r['verify_fail']} | log {r.get('log_name')} @ {r.get('log_mtime')}")
    lines.append("Nodes:")
    for n in s["nodes"]:
        flag = (" [repaired]" if n["repaired"] else "") + (" [rewritten]" if n["rewritten"] else "")
        lines.append(f"  {'  ' * n['depth']}{n['id']} {n['status']} attempts={n['attempts']}{flag} {n['title'][:60]}")
    lines.append("Recent events:")
    for e in s["events"][-6:]:
        lines.append(f"  {e.get('ts','')} {e.get('event','')} {e.get('id', e.get('parent',''))}")
    return "\n".join(lines)


CSS = """
body{font-family:-apple-system,system-ui,sans-serif;background:#0f1115;color:#e6e6e6;margin:24px}
h1{font-size:20px;margin:0 0 4px} .sub{color:#888;font-size:13px;margin-bottom:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:18px}
.card{background:#171a21;border:1px solid #242934;border-radius:10px;padding:14px}
.k{color:#8a93a6;font-size:12px;text-transform:uppercase;letter-spacing:.05em} .v{font-size:22px;font-weight:600;margin-top:4px}
.bar{height:10px;background:#242934;border-radius:6px;overflow:hidden;margin-top:10px}
.bar>div{height:100%;background:#3fb950}
table{border-collapse:collapse;width:100%;font-size:13px} td,th{border-bottom:1px solid #242934;padding:6px 8px;text-align:left}
.done{color:#3fb950}.pending{color:#8a93a6}.blocked{color:#f85149}.in_progress{color:#d29922}.split{color:#58a6ff}
.mono{font-family:ui-monospace,Menlo,monospace;font-size:12px;color:#aab}
"""


def render_html(s: dict, refresh: int | None) -> str:
    e = html.escape
    fp, lp, sy, r = s["forge_proc"], s["llama_proc"], s["system"], s["run"]
    tps = round(r["tokens_out"] / r["llm_seconds"], 1) if r["llm_seconds"] else 0
    def card(k, v, sub=""):
        return f'<div class="card"><div class="k">{e(k)}</div><div class="v">{e(str(v))}</div><div class="mono">{e(sub)}</div></div>'
    cards = [
        card("Progreso", f"{s['done']}/{s['total_leaves']}", f"{s['pct']}% de hojas"),
        card("Forge", "corriendo" if fp else "detenido", f"cpu {fp['cpu']}% · rss {fp['rss_mb']} MB · {fp['etime']}" if fp else ""),
        card("llama-server", f"{lp['rss_mb']} MB" if lp else "no encontrado", f"cpu {lp['cpu']}% · up {lp['etime']}" if lp else ""),
        card("Memoria sistema", f"{sy['mem_used_gb']} / {sy['mem_total_gb']} GB", f"load {sy['load']} · {sy['ncpu']} cores · disco {sy['disk_use']}"),
        card("LLM", f"{tps} tok/s", f"{r['turns']} turnos · in {r['tokens_in']} · out {r['tokens_out']}"),
        card("Verify", f"{r['verify_pass']} ✓ / {r['verify_fail']} ✗", f"log {r.get('log_name')} · {r.get('log_mtime')}"),
    ]
    rows = "".join(
        f'<tr><td class="mono">{"&nbsp;&nbsp;" * n["depth"]}{e(n["id"])}</td>'
        f'<td class="{e(n["status"])}">{e(n["status"])}</td><td>{n["attempts"]}</td>'
        f'<td>{"repaired " if n["repaired"] else ""}{"rewritten" if n["rewritten"] else ""}</td>'
        f'<td>{e(n["title"][:90])}</td></tr>'
        for n in s["nodes"])
    ev = "".join(f'<tr><td class="mono">{e(x.get("ts",""))}</td><td>{e(x.get("event",""))}</td><td>{e(str(x.get("id", x.get("parent",""))))}</td></tr>'
                 for x in s["events"][-10:][::-1])
    log_tail = "\n".join(e(l) for l in r["last_lines"])
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return f"""<!doctype html><html><head><meta charset="utf-8">{meta}<title>forge telemetry</title><style>{CSS}</style></head>
<body><h1>local-forge · telemetría</h1>
<div class="sub">{e(s['project'])} · actualizado {e(s['ts'])}</div>
<div class="grid">{''.join(cards)}</div>
<div class="card"><div class="k">Progreso</div><div class="bar"><div style="width:{s['pct']}%"></div></div></div>
<h3>Nodos</h3><div class="card"><table><tr><th>id</th><th>estado</th><th>intentos</th><th>ajustes</th><th>título</th></tr>{rows}</table></div>
<h3>Eventos recientes</h3><div class="card"><table>{ev}</table></div>
<h3>Últimas líneas del log</h3><div class="card mono" style="white-space:pre-wrap">{log_tail}</div>
</body></html>"""


def main():
    ap = argparse.ArgumentParser(description="local-forge telemetry")
    ap.add_argument("--dir", default=".")
    ap.add_argument("--html", help="write an HTML dashboard to this path")
    ap.add_argument("--watch", type=int, default=0, help="regenerate every N seconds (with --html)")
    args = ap.parse_args()
    root = pathlib.Path(args.dir).resolve()
    if not args.html:
        print(render_text(build_snapshot(root)))
        return
    out = pathlib.Path(args.html).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    while True:
        snap = build_snapshot(root)
        out.write_text(render_html(snap, args.watch or None), encoding="utf-8")
        if not args.watch:
            print(f"wrote {out}")
            return
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
