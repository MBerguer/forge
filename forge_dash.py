#!/usr/bin/env python3
"""
forge-dash: live dashboard for a local-forge run.

A sampler thread reads local state every --interval seconds and keeps a rolling history.
A tiny HTTP server on 127.0.0.1 serves the page and /api/state. The page polls /api/state
and redraws: KPIs, progress ring, system and LLM charts with hover, a node timeline, the
node tree, histograms, the event feed and the log tail.

Usage:
  forge_dash.py --dir /path/to/project [--port 8765] [--interval 2]
  then open http://127.0.0.1:8765
"""

import argparse
import collections
import datetime as dt
import json
import pathlib
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import forge_telemetry as ft  # noqa: E402
import forge_metrics as fm  # noqa: E402

HISTORY_LEN = 1800  # about 1 hour at 2s
STATE = {"now": None, "snap": None, "metrics": None, "history": collections.deque(maxlen=HISTORY_LEN), "error": None}
LOCK = threading.Lock()


KIND_ES = {
    "logic": "el test falla", "interface_mismatch": "el código no encaja con lo que espera otra parte",
    "not_compiled": "no compila", "verify_broken": "el comando de verificación está roto",
    "fake_pass": "pasó sin probar nada real", "not_serving": "el servidor no escucha en $PORT",
    "not_routed": "el servidor no responde rutas que la tarea promete", "unwired": "hay comandos sin conectar al main",
    "stuck": "mismo error sin cambios en el código", "timeout": "se pasó de tiempo",
}


def now_status(root: pathlib.Path, tasks: dict | None, run_log: pathlib.Path | None, now: float | None = None) -> dict:
    """One plain sentence for a person: what the run is doing right now, for how long, and why the last try failed."""
    now = now or time.time()
    evs = []
    ep = root / ".forge" / "events.jsonl"
    if ep.exists():
        for line in ep.read_text(encoding="utf-8", errors="ignore").splitlines()[-400:]:
            try:
                evs.append(json.loads(line))
            except ValueError:
                pass
    ts = lambda e: dt.datetime.strptime(e["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()
    tl = tasks.get("tasks", []) if isinstance(tasks, dict) else (tasks or [])
    byid = {t["id"]: t for t in tl if isinstance(t, dict) and "id" in t}
    out = {"text": "", "task": None, "fail": None, "turn": None, "log_age": None, "warn": ""}
    started = next((e for e in reversed(evs) if e.get("event") == "task_started"), None)
    last = evs[-1] if evs else None
    try:
        sup = json.loads((root / ".forge" / "supervisor.json").read_text())
    except (OSError, ValueError):
        sup = {}
    if sup.get("state") in ("finished", "stopped") or (last and last.get("event") in ("run_finished", "finished", "dag_finished")
                                                       and not sup.get("state") == "running"):
        why = {"budget": "se terminó el tiempo"}.get(sup.get("phase"), sup.get("last_decision") or "")
        out["text"] = f"La corrida terminó{': ' + why if why else ''}. No está trabajando."
        return out
    if started:
        tid = started["id"]
        t = byid.get(tid, {})
        since = now - ts(started)
        mx = t.get("max_attempts", 3)
        att = min(max(t.get("attempts") or 1, 1), mx)
        out["task"] = {"id": tid, "title": started.get("title", ""), "attempt": att,
                       "max": mx, "since_s": int(since)}
        fails = [e for e in evs if e.get("event") == "task_diagnosed" and e.get("id") == tid]
        if fails:
            f = fails[-1]
            out["fail"] = {"kind": f.get("kind"), "es": KIND_ES.get(f.get("kind"), f.get("kind")), "why": f.get("why", ""),
                           "count": len(fails)}
        invs = [e for e in evs if e.get("event") == "investigated" and e.get("id") == tid]
        if invs and invs[-1].get("lead"):
            out["lead"] = invs[-1]["lead"]
    if run_log and run_log.exists():
        out["log_age"] = int(now - run_log.stat().st_mtime)
        tail = run_log.read_text(encoding="utf-8", errors="ignore").splitlines()[-30:]
        turn = next((l for l in reversed(tail) if "[worker:" in l and "turn=" in l), None)
        if turn:
            try:
                out["turn"] = int(turn.split("turn=")[1].split()[0])
            except (IndexError, ValueError):
                pass
        lastl = next((l.strip() for l in reversed(tail) if l.strip()), "")
        if "[verify:" in lastl or "cmd=" in lastl:
            doing = "corriendo la verificación"
        elif "split" in lastl.lower():
            doing = "partiendo la tarea en sub-tareas"
        elif "acceptance" in lastl.lower():
            doing = "corriendo los tests de aceptación"
        else:
            doing = f"esperando al modelo local (turno {out['turn'] + 1 if out['turn'] else 1})"
    else:
        doing = "arrancando"
    tk = out["task"]
    if tk:
        mins = tk["since_s"] // 60
        out["text"] = f"Trabajando en {tk['id']} · intento {tk['attempt']} de {tk['max']} · {mins} min en esta tarea · {doing}."
        if mins >= 45:
            out["warn"] = f"{tk['id']} lleva {mins} min. Si falla otra vez se parte en sub-tareas o se bloquea."
    else:
        out["text"] = f"Planificando · {doing}."
    if out["log_age"] is not None and out["log_age"] > 900:
        out["warn"] = f"No hay salida nueva hace {out['log_age'] // 60} min. Puede estar colgado."
    return out


def sample(root: pathlib.Path):
    snap = ft.build_snapshot(root)
    tasks = ft.read_tasks(root)
    run_log = ft.latest_run_log(root)
    metrics = fm.compute(root, tasks, run_log)
    fp, lp, sy, run = snap["forge_proc"], snap["llama_proc"], snap["system"], snap["run"]
    point = {
        "t": time.time(),
        "forge_cpu": fp["cpu"] if fp else 0,
        "forge_rss": fp["rss_mb"] if fp else 0,
        "llama_cpu": lp["cpu"] if lp else 0,
        "llama_rss": lp["rss_mb"] if lp else 0,
        "mem_used": sy["mem_used_gb"],
        "load1": sy["load"][0],
        "done": snap["done"],
        "blocked": snap["counts"].get("blocked", 0),
        "pending": snap["counts"].get("pending", 0),
        "in_progress": snap["counts"].get("in_progress", 0),
        "tok_out": run["tokens_out"],
        "llm_s": run["llm_seconds"],
        "turns": run["turns"],
    }
    with LOCK:
        STATE["snap"] = snap
        STATE["metrics"] = metrics
        STATE["history"].append(point)
        STATE["error"] = None
        STATE["now"] = now_status(root, tasks, run_log)


def sampler(root: pathlib.Path, interval: float):
    while True:
        try:
            sample(root)
        except Exception as e:  # keep sampling through transient read errors
            with LOCK:
                STATE["error"] = f"{dt.datetime.now():%H:%M:%S} {e}"
        time.sleep(interval)


def make_handler():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, ctype, body: bytes):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/state"):
                with LOCK:
                    body = json.dumps({
                        "now": STATE.get("now"),
                        "snap": STATE["snap"],
                        "metrics": STATE["metrics"],
                        "history": list(STATE["history"]),
                        "error": STATE["error"],
                        "server_time": time.time(),
                    }, default=str).encode()
                return self._send(200, "application/json", body)
            if self.path in ("/", "/index.html"):
                return self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
            self._send(404, "text/plain", b"not found")

    return H


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FORGE · telemetry</title>
<style>
:root{--bg:#000;--fg:#f5f5f7;--mut:#86868b;--dim:#48484a;--hair:rgba(255,255,255,.10);--hair2:rgba(255,255,255,.2);
  --ok:#3ddc84;--run:#ffb020;--bad:#e82127;--pend:#5b5f66;--split:#8aa4ff;--blue:#7fdbff;--rose:#ff6b9a;color-scheme:dark}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--fg)}
body{font:13px/1.45 "Inter",-apple-system,system-ui,"Helvetica Neue",sans-serif;-webkit-font-smoothing:antialiased;overflow:hidden;
  display:flex;flex-direction:column;padding-left:max(24px,env(safe-area-inset-left,0px));padding-right:max(24px,env(safe-area-inset-right,0px))}
.mono{font-family:"SF Mono",ui-monospace,Menlo,monospace;font-variant-numeric:tabular-nums}
.mut{color:var(--mut)} .dim{color:var(--dim)}
header{display:flex;align-items:center;gap:16px;height:58px;flex:none;border-bottom:1px solid var(--hair)}
.brand{font-weight:600;font-size:12px;letter-spacing:.32em}
.brand span{color:var(--mut);font-weight:400;letter-spacing:.2em;margin-left:12px}
.live{display:inline-flex;align-items:center;gap:8px;font-size:10.5px;letter-spacing:.18em;text-transform:uppercase;color:var(--ok)}
.live i{width:6px;height:6px;border-radius:50%;background:var(--ok);box-shadow:0 0 10px var(--ok);animation:pulse 1.6s infinite}
.live.stale{color:var(--bad)} .live.stale i{background:var(--bad);box-shadow:0 0 10px var(--bad);animation:none}
.live.fin{color:var(--fg)} .live.fin i{background:var(--fg);box-shadow:none;animation:none}
.live.stop{color:var(--run)} .live.stop i{background:var(--run);box-shadow:none;animation:none}
.tiles.idle .tile.llm .v{opacity:.4}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.grow{flex:1}
.now{border:1px solid var(--hair2);border-left:3px solid var(--run);padding:8px 12px;margin:8px 0 0;font-size:13px;display:flex;flex-direction:column;gap:3px}
.now .t2{color:var(--mut);font-size:12px} .now .w{color:var(--run);font-size:12px} .now .f{color:#ff8a8d;font-size:12px}
.banner{display:none;border:1px solid var(--bad);color:#ff8a8d;padding:6px 12px;font-size:12px;margin:8px 0 0}

main{flex:1;min-height:0;display:grid;grid-template-rows:auto minmax(0,1fr) auto;gap:0;padding:10px 0 14px}

/* HERO: ring + big numbers with trend ghosts */
.hero{display:grid;grid-template-columns:200px 1fr;gap:28px;align-items:center;padding-bottom:12px;border-bottom:1px solid var(--hair)}
.ring{width:200px;height:200px;position:relative}
.ring .c{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}
.ring .big{font-size:56px;font-weight:200;letter-spacing:-.04em;line-height:1}
.ring .big small{font-size:20px;font-weight:300;color:var(--mut)}
.ring .lbl{font-size:10px;color:var(--mut);margin-top:10px;letter-spacing:.2em;text-transform:uppercase}
.bigs{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));height:100%}
.stat{position:relative;overflow:hidden;padding:4px 18px 4px 0;display:flex;flex-direction:column;justify-content:center;min-width:0}
.stat+.stat{border-left:1px solid var(--hair);padding-left:18px}
.stat .k{font-size:10px;color:var(--mut);text-transform:uppercase;letter-spacing:.2em;position:relative;z-index:1}
.stat .v{font-size:58px;font-weight:200;letter-spacing:-.035em;line-height:1.05;margin-top:6px;font-variant-numeric:tabular-nums;white-space:nowrap;position:relative;z-index:1}
.stat .v small{font-size:20px;font-weight:300;color:var(--mut);letter-spacing:0;margin-left:4px}
.stat .s{font-size:11px;color:var(--dim);margin-top:6px;position:relative;z-index:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

/* ghost trend: a faint sparkline sitting behind the number */
.ghost{position:absolute;left:0;right:0;bottom:0;height:70%;pointer-events:none;z-index:0}
.ghost svg{width:100%;height:100%;display:block}
.ghost path.line{fill:none;stroke-width:1.2;vector-effect:non-scaling-stroke;opacity:.55}
.ghost path.area{opacity:.10}
.hoverable{cursor:crosshair}

/* MID: timeline + tabs */
.mid{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);gap:28px;min-height:0;padding:14px 0}
.panel{min-height:0;display:flex;flex-direction:column}
.panel h3{margin:0 0 12px;font-size:10px;font-weight:500;color:var(--mut);text-transform:uppercase;letter-spacing:.22em;display:flex;align-items:center;gap:12px;flex:none}
.tabs{display:flex;gap:18px;flex:none}
.tabs button{background:none;border:0;padding:0 0 6px;color:var(--dim);font:inherit;font-size:10px;letter-spacing:.2em;text-transform:uppercase;cursor:pointer;border-bottom:1px solid transparent}
.tabs button.on{color:var(--fg);border-bottom-color:var(--fg)}
.tabbody{flex:1;min-height:0;overflow:auto;margin-top:10px}
.gantt{flex:1;min-height:0;display:flex;flex-direction:column;justify-content:space-evenly}
.grow-row{display:grid;grid-template-columns:110px 1fr;gap:14px;align-items:center}
.grow-row .lbl{font-size:11px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.track{position:relative;height:6px;background:rgba(255,255,255,.05)}
.track .bar{position:absolute;top:0;bottom:0;border-radius:1px;min-width:2px}
.track .bar.running{animation:glow 1.4s ease-in-out infinite}
@keyframes glow{0%,100%{box-shadow:0 0 0 rgba(255,176,32,0)}50%{box-shadow:0 0 12px rgba(255,176,32,.8)}}
.axis{display:flex;justify-content:space-between;font-size:10px;color:var(--dim);margin:8px 0 0 124px;letter-spacing:.12em;flex:none}
table{width:100%;border-collapse:collapse;font-size:12px}
th{text-align:left;color:var(--dim);font-weight:400;font-size:9.5px;text-transform:uppercase;letter-spacing:.18em;padding:0 10px 8px 0}
td{padding:6px 10px 6px 0;border-top:1px solid var(--hair);vertical-align:middle}
td:first-child{white-space:nowrap}
.st{display:inline-flex;align-items:center;gap:7px;font-size:10px;letter-spacing:.12em;text-transform:uppercase}
.st i{width:5px;height:5px;border-radius:50%;background:currentColor}
.st.done{color:var(--ok)} .st.in_progress{color:var(--run)} .st.blocked{color:var(--bad)} .st.pending{color:var(--pend)} .st.split{color:var(--split)}
.pips i{display:inline-block;width:12px;height:2px;background:rgba(255,255,255,.12);margin-right:3px;vertical-align:middle}
.pips i.on{background:var(--run)} .pips i.fail{background:var(--bad)} .pips i.ok{background:var(--ok)}
.tag{font-size:9px;letter-spacing:.14em;text-transform:uppercase;padding:1px 5px;border:1px solid var(--hair2);color:var(--mut);margin-left:6px;white-space:nowrap}
.hist{display:grid;gap:9px}
.hist .r{display:grid;grid-template-columns:84px 1fr 26px;gap:12px;align-items:center;font-size:11px;color:var(--mut)}
.hist .t{height:2px;background:rgba(255,255,255,.08)}
.hist .t div{height:100%;transition:width .6s}
.ev{display:grid;grid-template-columns:62px 10px 1fr;gap:10px;align-items:baseline;padding:6px 0;border-top:1px solid var(--hair);font-size:12px}
.ev:first-child{border-top:0}
.ev .t{color:var(--dim);font-size:11px}
.ev .d{width:5px;height:5px;border-radius:50%;transform:translateY(-1px)}
.ev .n{color:var(--mut);font-size:11px}
pre{margin:0;white-space:pre-wrap;word-break:break-word;font:11px/1.55 "SF Mono",ui-monospace,Menlo,monospace;color:#a1a1a6}
.errbox{border-left:2px solid var(--bad);padding:2px 0 2px 12px;margin-bottom:12px}
.errbox h4{margin:0 0 6px;font-size:9.5px;letter-spacing:.2em;text-transform:uppercase;color:var(--bad);font-weight:500}
.empty{color:var(--dim);font-size:12px}

/* TILES: system + LLM trends, always visible */
.tiles{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));border-top:1px solid var(--hair)}
.tile{position:relative;overflow:hidden;padding:14px 16px 12px 0;min-width:0;display:flex;flex-direction:column;justify-content:space-between;min-height:118px}
.tile+.tile{border-left:1px solid var(--hair);padding-left:16px}
.tile .k{font-size:10px;color:var(--mut);text-transform:uppercase;letter-spacing:.18em;position:relative;z-index:1}
.tile .v{font-size:40px;font-weight:200;letter-spacing:-.03em;line-height:1;position:relative;z-index:1;font-variant-numeric:tabular-nums;white-space:nowrap}
.tile .v small{font-size:14px;font-weight:300;color:var(--mut);margin-left:3px;letter-spacing:0}
.tile .s{font-size:10.5px;color:var(--dim);position:relative;z-index:1;white-space:nowrap}
.tile .ghost{height:62%}

/* header badges */
.badge{font-size:10px;letter-spacing:.18em;text-transform:uppercase;padding:3px 8px;border:1px solid var(--hair2);color:var(--mut);white-space:nowrap}
.badge b{font-weight:500;color:var(--fg)}
.badge.ok{border-color:rgba(61,220,132,.5);color:var(--ok)} .badge.bad{border-color:rgba(232,33,39,.6);color:#ff8a8d}

/* left panel view switch */
.mid.graphmode{grid-template-columns:minmax(0,1.7fr) minmax(0,1fr)}
.view{display:none;flex:1;min-height:0;flex-direction:column} .view.on{display:flex}
.legend{display:flex;gap:14px;margin-left:auto;font-size:9.5px;letter-spacing:.14em;color:var(--dim);text-transform:uppercase}
.legend i{display:inline-block;width:6px;height:6px;border-radius:50%;margin-right:6px;vertical-align:1px}
.legend .ln{display:inline-block;width:14px;height:0;border-top:1px dashed var(--blue);margin-right:6px;vertical-align:3px}

/* graph */
.graph{flex:1;min-height:0;position:relative}
.graph svg{position:absolute;inset:0;width:100%;height:100%;display:block;overflow:visible}
.graph .tree{fill:none;stroke:rgba(138,164,255,.35);stroke-width:1}
.graph .dep{fill:none;stroke:rgba(127,219,255,.16);stroke-width:1;stroke-dasharray:3 3}
.graph .dep.hl{stroke:rgba(127,219,255,.95);stroke-dasharray:none;stroke-width:1.4}
.graph .tree.hl{stroke:rgba(138,164,255,.95)}
.graph .nd{cursor:pointer}
.graph .nd text{font:10px "SF Mono",ui-monospace,Menlo,monospace;fill:var(--mut);text-anchor:middle;pointer-events:none}
.graph .nd.sel text{fill:var(--fg)}
.graph .halo{fill:none;stroke:#ffb020;stroke-width:1.5;animation:halo 1.6s ease-out infinite;transform-box:fill-box;transform-origin:center}
@keyframes halo{0%{opacity:.9;transform:scale(1)}100%{opacity:0;transform:scale(2.6)}}
.graph .flag{font:600 8px "SF Mono",ui-monospace,Menlo,monospace;fill:var(--rose)}
.detail{flex:none;height:118px;border-top:1px solid var(--hair);padding-top:10px;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:4px 24px;font-size:11.5px;overflow:hidden}
.detail .t1{grid-column:1/-1;display:flex;align-items:baseline;gap:12px;white-space:nowrap;overflow:hidden}
.detail .t1 .id{font-size:18px;font-weight:300;letter-spacing:-.01em}
.detail .t1 .ti{color:var(--mut);overflow:hidden;text-overflow:ellipsis}
.detail .kv{color:var(--dim);font-size:9.5px;letter-spacing:.16em;text-transform:uppercase;margin-right:8px}
.detail .cell{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.detail .err{grid-column:1/-1;color:#ff8a8d;font:10.5px/1.45 "SF Mono",ui-monospace,Menlo,monospace;white-space:pre-wrap;max-height:34px;overflow:hidden}

/* diagnosis tab */
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:18px}
.chip{font-size:10px;letter-spacing:.14em;text-transform:uppercase;padding:4px 9px;border:1px solid var(--hair2);color:var(--mut)}
.chip.ok{color:var(--ok);border-color:rgba(61,220,132,.45)} .chip.bad{color:#ff8a8d;border-color:rgba(232,33,39,.5)}
.kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0;margin-bottom:20px;border-top:1px solid var(--hair)}
.kpis div{padding:10px 0 4px}
.kpis .n{font-size:30px;font-weight:200;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.kpis .l{font-size:9.5px;color:var(--mut);letter-spacing:.16em;text-transform:uppercase}
.sub3{margin:0 0 10px;font-size:9.5px;font-weight:500;color:var(--mut);text-transform:uppercase;letter-spacing:.22em}
</style></head><body>
<header>
  <div class="brand">FORGE<span>TELEMETRY</span></div>
  <span class="live" id="live"><i></i><span id="livetxt">conectando</span></span>
  <span class="grow"></span>
  <span class="badge" id="bSup" hidden>supervisor <b>–</b></span>
  <span class="badge" id="bStack">stack <b>–</b></span>
  <span class="badge" id="bAcc">acceptance <b>pending</b></span>
  <span class="mono mut" id="proj" style="font-size:11px;letter-spacing:.1em"></span>
  <span class="mono dim" id="clock" style="font-size:11px;letter-spacing:.1em"></span>
</header>
<div class="banner" id="banner"></div>
<div class="now" id="now"><div id="nowTxt">conectando…</div><div class="t2" id="nowTitle"></div><div class="f" id="nowFail"></div><div class="t2" id="nowLead"></div><div class="w" id="nowWarn"></div></div>

<main>
  <!-- HERO -->
  <section class="hero">
    <div class="ring">
      <svg viewBox="0 0 200 200" width="200" height="200">
        <circle cx="100" cy="100" r="92" fill="none" stroke="rgba(255,255,255,.08)" stroke-width="1"/>
        <circle id="ringFg" cx="100" cy="100" r="92" fill="none" stroke="#f5f5f7" stroke-width="2.5" stroke-linecap="round" stroke-dasharray="0 578" transform="rotate(-90 100 100)" style="transition:stroke-dasharray .8s ease"/>
        <circle id="ringRun" cx="100" cy="100" r="92" fill="none" stroke="#ffb020" stroke-width="2.5" stroke-linecap="round" stroke-dasharray="0 578" transform="rotate(-90 100 100)" style="transition:stroke-dasharray .8s ease"/>
      </svg>
      <div class="c"><div class="big num" id="ringPct">0<small>%</small></div><div class="lbl" id="ringLbl">leaves</div></div>
    </div>
    <div class="bigs" id="stats"></div>
  </section>

  <!-- MID -->
  <section class="mid graphmode" id="mid">
    <div class="panel">
      <h3>
        <div class="tabs" id="views">
          <button data-view="graph" class="on">Graph</button>
          <button data-view="time">Timeline</button>
        </div>
        <span class="legend" id="legend">
          <span><i style="background:var(--ok)"></i>done</span><span><i style="background:var(--run)"></i>running</span>
          <span><i style="background:var(--pend)"></i>pending</span><span><i style="background:var(--bad)"></i>blocked</span>
          <span><i style="border:1.5px solid var(--split);width:7px;height:7px;box-sizing:border-box"></i>split</span>
          <span><span class="ln"></span>depends on</span>
        </span>
      </h3>
      <div class="view on" id="vgraph">
        <div class="graph" id="graph"></div>
        <div class="detail" id="detail"></div>
      </div>
      <div class="view" id="vtime">
        <div class="gantt" id="gantt"></div>
        <div class="axis" id="axis"></div>
      </div>
    </div>
    <div class="panel">
      <h3>
        <div class="tabs" id="tabs">
          <button data-tab="diag" class="on">Pipeline</button>
          <button data-tab="tree">Nodes</button>
          <button data-tab="events">Events</button>
          <button data-tab="hist">Attempts</button>
          <button data-tab="log">Log</button>
        </div>
      </h3>
      <div class="tabbody" id="tabbody"></div>
    </div>
  </section>

  <!-- TILES -->
  <section class="tiles" id="tiles"></section>
</main>

<script>
const C={white:'#f5f5f7',blue:'#8aa4ff',teal:'#7fdbff',amber:'#ffb020',rose:'#ff6b9a',ok:'#3ddc84',bad:'#e82127',pend:'#5b5f66',split:'#8aa4ff'};
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const f=(n,d=1)=>(n==null||isNaN(n))?'–':Number(n).toFixed(d);
const fmtDur=s=>{ if(s==null) return '–'; s=Math.round(s); const h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60; return h? `${h}h ${m}m` : m? `${m}m ${x}s` : `${x}s`; };
const hhmm=ts=>new Date(ts*1000).toLocaleTimeString('es-AR',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
const STATUS_COL={done:C.ok,in_progress:C.amber,blocked:C.bad,pending:C.pend,split:C.split};
const STATUS_ES={done:'done',in_progress:'running',blocked:'blocked',pending:'pending',split:'split'};

/* ghost trend: sparkline drawn behind a number. Hover swaps the number for the hovered sample. */
function ghost(host, vals, color, fmtFn){
  let g=host.querySelector('.ghost');
  if(!g){ g=document.createElement('div'); g.className='ghost'; host.prepend(g); }
  host._vals=vals; host._fmt=fmtFn; host._color=color;
  if(vals.length<2){ g.innerHTML=''; return; }
  const W=400,H=100,n=vals.length;
  const max=Math.max(...vals,1e-9), min=Math.min(...vals), span=(max-min)||Math.max(Math.abs(max),1);
  const pts=vals.map((v,i)=>[n>1?i*W/(n-1):W/2, H-4-((v-min)/span)*(H-12)]);
  const line='M'+pts.map(p=>p[0].toFixed(1)+','+p[1].toFixed(1)).join(' L');
  const area=line+` L${W},${H} L0,${H} Z`;
  const gid='g'+(host.dataset.gid||(host.dataset.gid=Math.random().toString(36).slice(2,8)));
  g.innerHTML=`<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    <defs><linearGradient id="${gid}" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${color}" stop-opacity=".9"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>
    <path class="area" d="${area}" fill="url(#${gid})"/>
    <path class="line" d="${line}" stroke="${color}"/></svg>`;
  if(!host._hoverBound){
    host._hoverBound=true;
    host.classList.add('hoverable');
    host.addEventListener('mousemove',e=>{
      const v=host._vals; if(!v||v.length<2) return;
      const r=host.getBoundingClientRect(); const px=(e.clientX-r.left)/r.width;
      const i=Math.max(0,Math.min(v.length-1,Math.round(px*(v.length-1))));
      const el=host.querySelector('[data-val]');
      if(el){ el.innerHTML=host._fmt(v[i]); el.dataset.hover='1'; }
      const sub=host.querySelector('[data-sub]');
      if(sub){ const ago=v.length-1-i; sub.textContent= ago? `${ago} ${ago===1?'sample':'samples'} ago` : 'now'; sub.dataset.hover='1'; }
    });
    host.addEventListener('mouseleave',()=>{
      const el=host.querySelector('[data-val]'); if(el){ el.innerHTML=host._fmt(host._vals.at(-1)); delete el.dataset.hover; }
      const sub=host.querySelector('[data-sub]'); if(sub){ sub.dataset.hover=''; }
      host._drawSub && host._drawSub();
    });
  }
}

function avg(arr){ return arr.length? arr.reduce((a,b)=>a+b,0)/arr.length : null; }
function rolling(arr,w){ return arr.map((_,i)=>avg(arr.slice(Math.max(0,i-w+1),i+1))); }

function renderHero(s,m,H){
  const pct=s.pct||0, c=s.counts||{}, tot=s.total_leaves||1;
  $('ringPct').innerHTML=Math.round(pct)+'<small>%</small>';
  $('ringLbl').textContent=`${s.done} of ${s.total_leaves} leaves`;
  const circ=2*Math.PI*92;
  $('ringFg').setAttribute('stroke-dasharray',`${(pct/100*circ).toFixed(1)} ${circ.toFixed(1)}`);
  const donePct=(c.done||0)/tot*100, runPct=(c.in_progress||0)/tot*100;
  $('ringRun').setAttribute('stroke-dasharray',`${(runPct/100*circ).toFixed(1)} ${circ.toFixed(1)}`);
  $('ringRun').setAttribute('transform',`rotate(${-90+donePct*3.6} 100 100)`);

  const tp=m.throughput, e=m.eta, vr=m.verify_pass_rate;
  const vSeries=rolling(m.series.verify.map(x=>x*100),10);
  const hd=H.map(p=>p.done), hp=H.map(p=>p.pending);
  const stats=[
    {k:'Leaves', v:`${s.done}<small>/${s.total_leaves}</small>`, sub:`${s.pct}% · blocked ${c.blocked||0}`, series:hd, color:C.white, fmt:v=>`${v}`},
    (s.run_state==='finished'
      ? {k:'Run', v:'done', sub:`finished in ${f(s.run.finished_min,1)} min`, series:hp, color:C.blue, fmt:v=>`${v}`}
      : {k:'ETA', v: e.eta_seconds!=null? fmtDur(e.eta_seconds):'–', sub: e.eta_seconds!=null? `up to ${fmtDur(e.eta_high_seconds)}`: (s.run_state==='stopped'?'run stopped':'waiting for nodes'), series:hp, color:C.blue, fmt:v=>`${v}`}),
    (()=>{ const pr=(m.pipeline&&m.pipeline.acceptance_progress)||[], last=pr.at(-1);
      return last&&last.total
        ? {k:'Acceptance', v:`${last.passed}<small>/${last.total}</small>`, sub:`black-box tests · ${Math.round(100*last.passed/last.total)}%`,
           series:pr.map(p=>p.total?100*p.passed/p.total:0), color:C.teal, fmt:v=>`${Math.round(v)}%`}
        : {k:'Nodes / hour', v:f(tp.nodes_per_hour,1), sub:`${tp.done_last_hour} in the last hour`, series:hd, color:C.teal, fmt:v=>f(v,1)}; })(),
    {k:'Verify pass', v: vr==null?'–':`${Math.round(vr)}<small>%</small>`, sub:`${m.series.verify.length} runs`, series:vSeries.length>1?vSeries:[0,0], color:C.ok, fmt:v=>`${Math.round(v)}%`},
    {k:'Avg node', v: fmtDur(tp.avg_node_seconds_recent5), sub:'last 5 nodes', series:m.timeline.filter(b=>b.status==='done').map(b=>b.seconds), color:C.amber, fmt:v=>fmtDur(v)},
  ];
  const host=$('stats');
  if(!host.dataset.built){
    host.innerHTML=stats.map((st,i)=>`<div class="stat" id="st${i}"><div class="k">${st.k}</div><div class="v" data-val>${st.v}</div><div class="s" data-sub>${st.sub}</div></div>`).join('');
    host.dataset.built='1';
  }
  stats.forEach((st,i)=>{
    const el=$('st'+i);
    el.querySelector('.k').textContent=st.k;
    if(!el.querySelector('[data-val]').dataset.hover){ el.querySelector('[data-val]').innerHTML=st.v; }
    if(!el.querySelector('[data-sub]').dataset.hover){ el.querySelector('[data-sub]').textContent=st.sub; }
    el._drawSub=null;
    // ghost is cached per element; hover uses the live fmt
    el.dataset.fmt='1';
    ghost(el, st.series, st.color, st.fmt);
  });
}

function renderGantt(m){
  const tl=m.timeline.slice(-10);
  if(!tl.length){ $('gantt').innerHTML='<div class="empty">No nodes started yet.</div>'; $('axis').innerHTML=''; return; }
  const t0=Math.min(...tl.map(b=>b.start)), t1=Math.max(...tl.map(b=>b.end||b.start), Date.now()/1000);
  const span=Math.max(t1-t0,1);
  $('gantt').innerHTML=tl.map(b=>{
    const left=((b.start-t0)/span*100), w=Math.max(((b.end-b.start)/span*100),0.5);
    const col=STATUS_COL[b.status]||C.pend;
    return `<div class="grow-row"><div class="lbl mono" title="${esc(b.title)}">${esc(b.id)}</div>
      <div class="track" title="${esc(b.id)} · ${STATUS_ES[b.status]||b.status} · ${fmtDur(b.seconds)}"><div class="bar ${b.status==='in_progress'?'running':''}" style="left:${left.toFixed(2)}%;width:${w.toFixed(2)}%;background:${col}"></div></div></div>`;
  }).join('');
  $('axis').innerHTML=`<span>${hhmm(t0)}</span><span>${hhmm(t0+span/2)}</span><span>${hhmm(t1)}</span>`;
}

const DIAG_ES={fake_pass:'fake pass',timeout:'timeout',gate:'broke the gate',missing_dependency:'missing dependency',
  interface_mismatch:'interface mismatch',verify_broken:'broken verify',logic:'logic'};
let VIEW='graph', HOVER=null, PIN=null;

/* Decomposition tree (split parent -> children) laid out top-down, plus dependency arcs between nodes. */
function renderGraph(s){
  const host=$('graph'); const nodes=s.nodes||[];
  if(!nodes.length){ host.innerHTML='<div class="empty">No plan yet.</div>'; $('detail').innerHTML=''; return; }
  const byId=new Map(nodes.map(n=>[n.id,n]));
  const parentOf=id=>{ const i=id.lastIndexOf('.'); if(i<0) return null; const p=id.slice(0,i); return byId.has(p)?p:null; };
  const kids=new Map(), roots=[];
  nodes.forEach(n=>{ const p=parentOf(n.id); if(p){ if(!kids.has(p)) kids.set(p,[]); kids.get(p).push(n.id); } else roots.push(n.id); });
  const pos=new Map(); let slot=0, maxD=0;
  const walk=(id,d)=>{ maxD=Math.max(maxD,d); const ch=kids.get(id)||[];
    if(!ch.length){ pos.set(id,{x:slot++,d}); return pos.get(id).x; }
    const xs=ch.map(c=>walk(c,d+1)); const x=(xs[0]+xs[xs.length-1])/2; pos.set(id,{x,d}); return x; };
  roots.forEach(r=>walk(r,0));
  const W=host.clientWidth||800, H=host.clientHeight||300, padX=26, padT=46, padB=30;
  const slots=Math.max(slot,1), sw=(W-2*padX)/slots;
  const X=x=>padX+(x+.5)*sw, Y=d=> maxD? padT+d*(H-padT-padB)/maxD : H/2;
  const P=id=>{ const p=pos.get(id); return [X(p.x),Y(p.d)]; };
  let tree='', deps='';
  kids.forEach((ch,p)=>ch.forEach(c=>{ const [x1,y1]=P(p), [x2,y2]=P(c), my=(y1+y2)/2;
    tree+=`<path class="tree" data-a="${esc(p)}" data-b="${esc(c)}" d="M${x1},${y1} C${x1},${my} ${x2},${my} ${x2},${y2}"/>`; }));
  nodes.forEach(n=>(n.depends_on||[]).forEach(dep=>{ if(!pos.has(dep)||n.status==='split') return;
    const [x1,y1]=P(dep), [x2,y2]=P(n.id); const lift=Math.min(36,10+Math.abs(x2-x1)*.12);
    deps+=`<path class="dep" data-a="${esc(dep)}" data-b="${esc(n.id)}" marker-end="url(#arr)" d="M${x1},${y1-8} Q${(x1+x2)/2},${Math.min(y1,y2)-8-lift} ${x2},${y2-8}"/>`; }));
  const labelAll=sw>=22;
  const nd=nodes.map(n=>{ const [x,y]=P(n.id), root=!parentOf(n.id), r=root?7.5:5.5, col=STATUS_COL[n.status]||C.pend;
    const shape= n.status==='split'
      ? `<circle r="${r}" cx="${x}" cy="${y}" fill="#000" stroke="${C.split}" stroke-width="1.5"/>`
      : `<circle r="${r}" cx="${x}" cy="${y}" fill="${col}"/>`;
    const halo= n.status==='in_progress'? `<circle class="halo" r="${r}" cx="${x}" cy="${y}"/>` : '';
    const lbl= root? n.id : (labelAll? n.id.slice(n.id.lastIndexOf('.')) : '');
    const flags=(n.repaired?'R':'')+(n.rewritten?'W':'');
    const fl= flags? `<text class="flag" x="${x+r+2}" y="${y-r}">${flags}</text>` : '';
    const sel=(n.id===(PIN||HOVER))?' sel':'';
    return `<g class="nd${sel}" data-id="${esc(n.id)}"><circle r="13" cx="${x}" cy="${y}" fill="transparent"/>${halo}${shape}${fl}<text x="${x}" y="${root? y-r-7 : y+r+13}">${esc(lbl)}</text></g>`;
  }).join('');
  host.innerHTML=`<svg viewBox="0 0 ${W} ${H}"><defs><marker id="arr" viewBox="0 0 6 6" refX="5" refY="3" markerWidth="5" markerHeight="5" orient="auto"><path d="M0,0 L6,3 L0,6 z" fill="rgba(127,219,255,.6)"/></marker></defs>
    <g>${tree}</g><g>${deps}</g><g>${nd}</g></svg>`;
  host.querySelectorAll('.nd').forEach(g=>{
    g.addEventListener('mouseenter',()=>{ HOVER=g.dataset.id; highlight(); renderDetail(s); });
    g.addEventListener('mouseleave',()=>{ HOVER=null; highlight(); renderDetail(s); });
    g.addEventListener('click',()=>{ PIN= PIN===g.dataset.id? null : g.dataset.id; highlight(); renderDetail(s); });
  });
  highlight(); renderDetail(s);
}
function highlight(){
  const id=PIN||HOVER;
  document.querySelectorAll('#graph path.dep, #graph path.tree').forEach(p=>p.classList.toggle('hl', !!id && (p.dataset.a===id||p.dataset.b===id)));
  document.querySelectorAll('#graph .nd').forEach(g=>g.classList.toggle('sel', g.dataset.id===id));
}
function renderDetail(s){
  const nodes=s.nodes||[];
  const cur=nodes.find(n=>n.status==='in_progress') || nodes.filter(n=>n.status==='blocked').at(-1) || nodes.filter(n=>n.status==='pending')[0] || nodes.at(-1);
  const n=nodes.find(x=>x.id===(PIN||HOVER)) || cur; if(!n){ $('detail').innerHTML=''; return; }
  const mode= PIN? 'pinned' : HOVER? '' : 'following';
  const err= n.last_error && n.status!=='done' ? `<div class="err">${esc(n.last_error.split('\n').slice(-3).join('\n'))}</div>` : '';
  $('detail').innerHTML=`<div class="t1"><span class="id mono">${esc(n.id)}</span><span class="st ${esc(n.status)}"><i></i>${esc(STATUS_ES[n.status]||n.status)}</span>
      <span class="ti">${esc(n.title)}</span><span class="grow"></span><span class="dim" style="font-size:10px;letter-spacing:.16em;text-transform:uppercase">${mode}</span></div>
    <div class="cell"><span class="kv">verify</span><span class="mono">${esc(n.verify_cmd)}</span></div>
    <div class="cell"><span class="kv">attempts</span>${n.attempts}/${n.max_attempts}${n.diagnosis?` <span class="kv" style="margin-left:14px">diagnosis</span>${esc(DIAG_ES[n.diagnosis]||n.diagnosis)}`:''}</div>
    <div class="cell"><span class="kv">files</span><span class="mono">${esc((n.files_owned||[]).join(', ')||'–')}</span></div>
    <div class="cell"><span class="kv">depends on</span><span class="mono">${esc((n.depends_on||[]).join(', ')||'–')}</span></div>${err}`;
}
function renderBadges(s,m){
  const ps=s.pipeline||{}, acc=(m.pipeline&&m.pipeline.acceptance)||[];
  $('bStack').innerHTML=`stack <b>${esc(ps.stack||'–')}</b>`;
  const sv=ps.supervisor||{}, bs=$('bSup');
  bs.hidden=!sv.state;
  if(sv.state){
    const left= sv.deadline_ts? Math.max(0,sv.deadline_ts-Date.now()/1000) : null;
    bs.className='badge'+(sv.state==='running'?' ok':((sv.state==='failed'||(sv.state==='finished'&&sv.phase!=='done'))?' bad':''));
    bs.innerHTML=`supervisor <b>${esc(sv.phase||sv.state)}</b>${sv.restarts?` · ${sv.restarts} reinicios`:''}${left!=null&&sv.state==='running'?` · quedan ${fmtDur(left)}`:''}`;
    bs.title=sv.last_decision||'';
  }
  const last=acc.at(-1), b=$('bAcc');
  b.className='badge'+(last?(last.ok?' ok':' bad'):'');
  b.innerHTML= last? `acceptance <b>${last.ok?'passes':'fails'}</b> · round ${last.round}` : 'acceptance <b>pending</b>';
}
let TAB='diag', LAST=null;
function renderTab(s,m){
  const b=$('tabbody');
  if(TAB==='diag'){
    const p=m.pipeline||{}, ps=s.pipeline||{}, ev=m.events||{}, se=m.series||{};
    const acc=(p.acceptance||[]).map(a=>`<span class="chip ${a.ok?'ok':'bad'}">round ${a.round} · ${a.ok?'passes':'fails'}</span>`).join('');
    const es=se.early_stop_turns||[];
    const kp=[[p.gate_failed||0,'gate failed'],[se.early_stops||0,'early stops'],[es.length?f(avg(es),1):'–','avg stop turn'],
              [ev.verify_repaired||0,'verify repaired'],[ev.split||0,'splits'],[ev.rewritten||0,'rewrites'],
              [p.qa_tests||0,'QA tests'],[(p.spec_reviews||[]).length,'spec reviews'],[(p.lessons||[]).length,'new lessons']];
    const dg=Object.fromEntries(Object.entries(p.diagnoses||{}).map(([k,v])=>[DIAG_ES[k]||k,v]));
    const hist=(obj,col)=>{ const en=Object.entries(obj); const mx=Math.max(...en.map(e=>e[1]),1); return en.length? en.map(([k,v])=>`<div class="r"><span>${esc(k)}</span><div class="t"><div style="width:${(v/mx*100).toFixed(1)}%;background:${col}"></div></div><span class="num" style="text-align:right">${v}</span></div>`).join('') : '<div class="empty">no failures diagnosed</div>'; };
    b.innerHTML=`<div class="chips"><span class="chip">stack · ${esc(ps.stack||'–')}</span><span class="chip">fix round · ${ps.fix_round||0}</span>${acc||'<span class="chip">acceptance · pending</span>'}</div>
      <div class="kpis">${kp.map(([n,l])=>`<div><div class="n">${n}</div><div class="l">${l}</div></div>`).join('')}</div>
      <div class="sub3">Failure diagnosis</div><div class="hist" style="margin-bottom:18px">${hist(dg,C.rose)}</div>
      ${(p.lessons||[]).length?`<div class="sub3">Lessons from this run</div><pre style="margin-bottom:18px">${esc(p.lessons.map(x=>'· '+x).join('\n'))}</pre>`:''}
      <div class="sub3">Smoke test</div><pre>${esc(ps.smoke_cmd||'no smoke_cmd declared')}</pre>`;
  } else if(TAB==='tree'){
    const pipOf=n=>{ const a=Math.min(n.attempts,3); let h=''; for(let i=1;i<=3;i++){ const cls=i<=a?(n.status==='done'?'ok':(n.status==='blocked'?'fail':'on')):''; h+=`<i class="${cls}"></i>`; } return `<span class="pips">${h}</span>`; };
    b.innerHTML='<table><tr><th>node</th><th>state</th><th>att.</th><th>title</th></tr>'+s.nodes.map(n=>
      `<tr><td class="mono">${'<span style="display:inline-block;width:'+(n.depth*12)+'px"></span>'}${esc(n.id)}</td>
       <td><span class="st ${esc(n.status)}"><i></i>${esc(STATUS_ES[n.status]||n.status)}</span></td>
       <td>${pipOf(n)}</td>
       <td>${esc(n.title.slice(0,70))}${n.repaired?'<span class="tag">verify reparado</span>':''}${n.rewritten?'<span class="tag">reescrito</span>':''}</td></tr>`).join('')+'</table>';
  } else if(TAB==='events'){
    const EVCOL={task_started:C.amber,task_done:C.ok,task_blocked:C.bad,task_split:C.split,task_rewritten:C.rose,verify_repaired:C.teal,plan_created:C.blue,milestone_expanded:C.blue,
      task_diagnosed:C.rose,gate_failed:C.bad,acceptance:C.white,fix_planned:C.amber,spec_reviewed:C.blue,acceptance_written:C.teal,
      acceptance_progress:C.teal,lesson_learned:C.amber,acceptance_tests_revised:C.rose,run_finished:C.white,milestone_complete:C.ok};
    const EVLBL={task_started:'started',task_done:'done',task_blocked:'blocked',task_split:'split',task_rewritten:'rewritten',verify_repaired:'verify repaired',plan_created:'plan created',milestone_expanded:'new milestone',
      task_diagnosed:'diagnosis',gate_failed:'gate failed',acceptance:'acceptance',fix_planned:'fix round',spec_reviewed:'spec reviewed',
      acceptance_written:'QA wrote tests',acceptance_progress:'acceptance tests',lesson_learned:'lesson learned',
      acceptance_tests_revised:'QA fixed tests',run_finished:'run finished',milestone_complete:'project complete'};
    const ev=s.events.slice().reverse().slice(0,30);
    b.innerHTML= ev.length? ev.map(e=>{
      let id=e.id||(e.children? e.parent+' → '+e.children.join(', '):e.parent)||'';
      if(e.event==='task_diagnosed') id+=' · '+(DIAG_ES[e.kind]||e.kind);
      if(e.event==='acceptance') id=(e.ok?'OK':'FAIL')+' · round '+(e.round||0);
      if(e.event==='fix_planned') id='round '+e.round+' · '+e.count+' tasks';
      if(e.event==='acceptance_progress') id=`${e.passed}/${e.total} · ${e.id}`;
      if(e.event==='spec_reviewed') id= e.issues? `${e.issues} issues` : 'approved';
      if(e.event==='acceptance_written') id=`${e.tests} tests`;
      if(e.event==='lesson_learned') id=(e.lesson||'').slice(0,60);
      return `<div class="ev"><span class="t mono">${esc((e.ts||'').slice(11,19))}</span><span class="d" style="background:${EVCOL[e.event]||C.pend}"></span><div><span>${esc(EVLBL[e.event]||e.event)}</span> <span class="n mono">${esc(id)}</span></div></div>`;}).join('') : '<div class="empty">no events</div>';
  } else if(TAB==='hist'){
    const hist=(obj,col,lab)=>{ const en=Object.entries(obj); const mx=Math.max(...en.map(e=>e[1]),1); return en.length? en.map(([k,v])=>`<div class="r"><span>${lab(k)}</span><div class="t"><div style="width:${(v/mx*100).toFixed(1)}%;background:${col}"></div></div><span class="num" style="text-align:right">${v}</span></div>`).join('') : '<div class="empty">–</div>'; };
    b.innerHTML=`<div class="hist" style="margin-bottom:22px">${hist(m.attempts_hist,C.amber,k=>k+(k==='1'?' attempt':' attempts'))}</div>
      <div class="panel" style="margin-bottom:0"><h3 style="margin-top:6px">Profundidad</h3></div>
      <div class="hist">${hist(m.depth_hist,C.split,k=>'nivel '+k)}</div>`;
  } else if(TAB==='log'){
    const se=m.series;
    b.innerHTML=(se.last_verify_output?`<div class="errbox"><h4>Last failing verify output</h4><pre>${esc(se.last_verify_output)}</pre></div>`:'')+
      `<pre>${esc((s.run.last_lines||[]).join('\n'))}</pre>`;
  }
}

function renderNow(n){
  if(!n) return;
  $('nowTxt').textContent=n.text||'';
  $('nowTitle').textContent=n.task? n.task.title : '';
  $('nowFail').textContent=n.fail? `Último fallo (${n.fail.count} fallos en esta tarea en total): ${n.fail.es}${n.fail.why? ' · '+n.fail.why : ''}` : '';
  $('nowWarn').textContent=n.warn||'';
  $('nowLead').textContent=n.lead? 'Investigación: '+n.lead : '';
}

function render(j){
  const s=j.snap, m=j.metrics, H=j.history||[];
  if(j.error){ $('banner').style.display='block'; $('banner').textContent='Error de muestreo: '+j.error; } else $('banner').style.display='none';
  renderNow(j.now);
  if(!s||!m) return;
  $('proj').textContent=s.project.split('/').slice(-2).join('/');
  $('clock').textContent=new Date().toLocaleTimeString('es-AR');
  renderHero(s,m,H);
  renderBadges(s,m);
  if(VIEW==='graph') renderGraph(s); else renderGantt(m);
  renderTab(s,m);

  // tiles: last value big, ghost trend behind, hover shows sample
  const sv=k=>H.map(p=>p[k]);
  const tiles=[
    {k:'CPU forge', series:sv('forge_cpu'), color:C.white, unit:'%', dec:1, fmt:v=>f(v,1)+'<small>%</small>'},
    {k:'RAM llama', series:H.map(p=>p.llama_rss/1024), color:C.blue, unit:' GB', dec:2, fmt:v=>f(v,1)+'<small>GB</small>'},
    {k:'System memory', series:sv('mem_used'), color:C.teal, unit:' GB', dec:1, fmt:v=>f(v,1)+'<small>GB</small>'},
    {k:'Turn latency', llm:1, series:m.series.turn_dt, color:C.amber, unit:' s', dec:1, fmt:v=>f(v,1)+'<small>s</small>'},
    {k:'Speed', llm:1, series:m.series.tok_s, color:C.teal, unit:' tok/s', dec:1, fmt:v=>f(v,0)+'<small>tok/s</small>'},
    {k:'Context', llm:1, series:m.series.prompt_tok, color:C.rose, unit:' tok', dec:0, fmt:v=>f(v/1000,1)+'<small>k tok</small>'},
  ];
  const host=$('tiles');
  host.classList.toggle('idle', s.run_state!=='running');
  if(!host.dataset.built){
    host.innerHTML=tiles.map((t,i)=>`<div class="tile${t.llm?' llm':''}" id="tl${i}"><div class="k">${t.k}</div><div class="v" data-val></div><div class="s" data-sub></div></div>`).join('');
    host.dataset.built='1';
  }
  tiles.forEach((t,i)=>{
    const el=$('tl'+i);
    const last=t.series.length? t.series[t.series.length-1] : null;
    const valEl=el.querySelector('[data-val]');
    if(!valEl.dataset.hover) valEl.innerHTML= last==null? '–' : t.fmt(last);
    const sub=el.querySelector('[data-sub]');
    if(!sub.dataset.hover){ const mn=t.series.length?Math.min(...t.series):null, mx=t.series.length?Math.max(...t.series):null;
      sub.textContent= last==null?'no data': (t.llm && s.run_state!=='running' ? `last turn of the run · max ${f(mx,t.dec)}` : `min ${f(mn,t.dec)} · max ${f(mx,t.dec)}`); }
    ghost(el, t.series, t.color, t.fmt);
  });
}

let lastState=null;
async function tick(){
  try{
    const r=await fetch('/api/state',{cache:'no-store'});
    const j=await r.json();
    const st=j.snap&&j.snap.run_state, L=$('live');
    L.classList.remove('stale','fin','stop');
    if(st==='finished'){ L.classList.add('fin'); $('livetxt').textContent=`run finished · ${f(j.snap.run.finished_min,1)} min`; }
    else if(st==='stopped'){ L.classList.add('stop'); $('livetxt').textContent='run stopped'; }
    else if(st==='idle'){ L.classList.add('fin'); $('livetxt').textContent='no run'; }
    else $('livetxt').textContent='live';
    lastState=j; render(j);
  }catch(e){
    $('live').classList.add('stale'); $('livetxt').textContent='offline';
  }
}
document.getElementById('tabs').addEventListener('click',e=>{
  const b=e.target.closest('button'); if(!b) return;
  TAB=b.dataset.tab;
  document.querySelectorAll('#tabs button').forEach(x=>x.classList.toggle('on',x===b));
  if(lastState&&lastState.snap) renderTab(lastState.snap,lastState.metrics);
});
document.getElementById('views').addEventListener('click',e=>{
  const b=e.target.closest('button'); if(!b) return;
  VIEW=b.dataset.view;
  document.querySelectorAll('#views button').forEach(x=>x.classList.toggle('on',x===b));
  $('vgraph').classList.toggle('on',VIEW==='graph'); $('vtime').classList.toggle('on',VIEW==='time');
  $('mid').classList.toggle('graphmode',VIEW==='graph'); $('legend').style.display= VIEW==='graph'?'':'none';
  if(lastState&&lastState.snap) render(lastState);
});
window.addEventListener('resize',()=>{ if(lastState&&lastState.snap&&VIEW==='graph') renderGraph(lastState.snap); });
tick(); setInterval(tick,2000);
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description="forge live dashboard")
    ap.add_argument("--dir", default=".")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--interval", type=float, default=2.0)
    args = ap.parse_args()
    root = pathlib.Path(args.dir).resolve()
    sample(root)
    threading.Thread(target=sampler, args=(root, args.interval), daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler())
    print(f"forge-dash on http://127.0.0.1:{args.port} (project {root})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
