#!/usr/bin/env python3
"""
forge_mcp: a local MCP server (stdio) for local-forge. Any MCP client (Claude Code, Claude Desktop, others)
can start and follow a project from one prompt.

Tools:
  forge_start(prompt)    intake + doctor + project folder + dashboard + supervisor. Returns folder and dashboard URL.
  forge_status(project?) state, progress, restarts and dashboard of one or every project.
  forge_stop(project)    stops the supervisor, the run and the dashboard.
  forge_resume(project)  restarts a stopped or dead project with the budget it has left.

Register in Claude Code:
  claude mcp add --scope user local-forge -- python3 /path/to/forge_mcp.py
"""

import json
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
LF = HERE / "local_forge.py"
PROTOCOL = "2025-06-18"

TOOLS = [
    {"name": "forge_start",
     "description": "Start an autonomous local coding project from one natural-language prompt. The pipeline picks the "
                    "name, language stack, idea and time budget, checks the machine, then plans, builds, tests and keeps "
                    "improving it in the background. Example: 'reimplement mitame in go, 24 hours'.",
     "inputSchema": {"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"]}},
    {"name": "forge_status",
     "description": "State of local-forge projects: running, finished, stopped or dead, tasks done, restarts, last decision and dashboard URL.",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string", "description": "Project name; omit for all"}}}},
    {"name": "forge_stop",
     "description": "Stop a local-forge project (supervisor, run and dashboard).",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}}, "required": ["project"]}},
    {"name": "forge_resume",
     "description": "Resume a stopped or dead local-forge project with the time budget it has left.",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}}, "required": ["project"]}},
]


def run_cli(*args: str, timeout: int = 600) -> tuple[int, str]:
    p = subprocess.run([sys.executable, str(LF), *args], capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def call_tool(name: str, a: dict) -> tuple[str, bool]:
    if name == "forge_start":
        rc, out = run_cli("start", "--json", a["prompt"])
        return out.strip().splitlines()[-1] if out.strip() else "no output", rc != 0
    if name == "forge_status":
        rc, out = run_cli("ps", "--json", timeout=60)
        try:
            rows = json.loads(out.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return out, True
        if a.get("project"):
            rows = [r for r in rows if r["name"] == a["project"]]
        return json.dumps(rows, ensure_ascii=False, indent=2), False
    if name == "forge_stop":
        rc, out = run_cli("stop", "--json", a["project"], timeout=60)
        return out.strip(), rc != 0
    if name == "forge_resume":
        rc, out = run_cli("resume", a["project"], timeout=60)
        return out.strip(), rc != 0
    return f"unknown tool {name}", True


def handle(msg: dict) -> dict | None:
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:  # notification
        return None
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion", PROTOCOL), "capabilities": {"tools": {}},
                  "serverInfo": {"name": "local-forge", "version": "1.0.0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            text, is_err = call_tool(params.get("name", ""), params.get("arguments") or {})
        except Exception as e:
            text, is_err = f"{type(e).__name__}: {e}", True
        result = {"content": [{"type": "text", "text": text}], "isError": is_err}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
