#!/usr/bin/env python3
"""
forge_setup: one command that wires forge into the tools you already use.

  local-forge setup            install everything it can find, skip the rest
  local-forge setup --dry-run  print what it would change
  local-forge setup --remove   undo it

What it installs, when the tool is present:
  - the `local-forge` command in ~/.local/bin
  - /forge, /forge-status, /forge-resume, /forge-stop for OpenCode (also used by T3 Code), Claude Code and Codex
  - the local-forge MCP server for OpenCode, Claude Code and Codex

Every step is idempotent and backs up a config file before it edits it.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
COMMANDS_DIR = HERE / "commands"
MCP_PATH = HERE / "forge_mcp.py"
LF_PATH = HERE / "local_forge.py"
NAME = "local-forge"


def _targets(home: pathlib.Path) -> list[dict]:
    """Each client: where its slash commands live and how it registers MCP servers."""
    return [
        {"client": "OpenCode / T3 Code", "detect": [home / ".config" / "opencode"], "bin": "opencode",
         "commands": home / ".config" / "opencode" / "commands", "mcp": "opencode", "config": home / ".config" / "opencode" / "opencode.json"},
        {"client": "Claude Code", "detect": [home / ".claude"], "bin": "claude",
         "commands": home / ".claude" / "commands", "mcp": "claude", "config": None},
        {"client": "Codex", "detect": [home / ".codex"], "bin": "codex",
         "commands": home / ".codex" / "prompts", "mcp": "codex", "config": home / ".codex" / "config.toml"},
    ]


def _backup(p: pathlib.Path):
    if p.exists():
        shutil.copy2(p, p.with_name(p.name + f".bak-forge-{time.strftime('%Y%m%d%H%M%S')}"))


def _say(rows: list, status: str, what: str, detail: str = ""):
    rows.append({"status": status, "what": what, "detail": detail})


# ---- bin
def setup_bin(home: pathlib.Path, rows: list, dry: bool, remove: bool):
    link = home / ".local" / "bin" / NAME
    if remove:
        if link.is_symlink() and link.resolve() == LF_PATH:
            if not dry:
                link.unlink()
            _say(rows, "removed", "command", str(link))
        return
    if link.is_symlink() and link.resolve() == LF_PATH:
        _say(rows, "ok", "command", f"{link} (already linked)")
    elif link.exists() and not link.is_symlink():
        _say(rows, "skip", "command", f"{link} is a real file; leaving it alone")
        return
    else:
        if not dry:
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink():
                link.unlink()
            link.symlink_to(LF_PATH)
            LF_PATH.chmod(LF_PATH.stat().st_mode | 0o111)
        _say(rows, "added", "command", f"{link} -> {LF_PATH}")
    if str(link.parent) not in os.environ.get("PATH", "").split(os.pathsep):
        _say(rows, "warn", "PATH", f"add {link.parent} to your PATH (export PATH=\"$HOME/.local/bin:$PATH\")")


# ---- slash commands
def setup_commands(t: dict, rows: list, dry: bool, remove: bool):
    dest = t["commands"]
    for src in sorted(COMMANDS_DIR.glob("forge*.md")):
        target = dest / src.name
        if remove:
            if target.exists():
                if not dry:
                    target.unlink()
                _say(rows, "removed", f"{t['client']} /{src.stem}", str(target))
            continue
        same = target.exists() and target.read_bytes() == src.read_bytes()
        if not same and not dry:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
        _say(rows, "ok" if same else "added", f"{t['client']} /{src.stem}", str(target))


# ---- MCP
def _mcp_opencode(t: dict, rows: list, dry: bool, remove: bool):
    cfg = t["config"]
    try:
        data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {"$schema": "https://opencode.ai/config.json"}
    except json.JSONDecodeError:
        _say(rows, "skip", f"{t['client']} MCP", f"{cfg} has comments or invalid JSON. Add by hand: "
             + json.dumps({"mcp": {NAME: {"type": "local", "command": ["python3", str(MCP_PATH)], "enabled": True}}}))
        return
    mcp = data.setdefault("mcp", {})
    want = {"type": "local", "command": ["python3", str(MCP_PATH)], "enabled": True}
    if remove:
        if NAME in mcp:
            mcp.pop(NAME)
            if not dry:
                _backup(cfg)
                cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            _say(rows, "removed", f"{t['client']} MCP", str(cfg))
        return
    if mcp.get(NAME) == want:
        _say(rows, "ok", f"{t['client']} MCP", str(cfg))
        return
    mcp[NAME] = want
    if not dry:
        _backup(cfg)
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _say(rows, "added", f"{t['client']} MCP", str(cfg))


def _mcp_claude(t: dict, rows: list, dry: bool, remove: bool, use_cli: bool):
    exe = shutil.which("claude") if use_cli else None
    manual = f"claude mcp add --scope user {NAME} -- python3 {MCP_PATH}"
    if not exe:
        _say(rows, "skip", f"{t['client']} MCP", f"claude CLI not on PATH. Run: {manual}")
        return
    if dry:
        _say(rows, "added", f"{t['client']} MCP", manual if not remove else f"claude mcp remove --scope user {NAME}")
        return
    subprocess.run([exe, "mcp", "remove", "--scope", "user", NAME], capture_output=True, text=True, timeout=60)
    if remove:
        _say(rows, "removed", f"{t['client']} MCP", "user scope")
        return
    p = subprocess.run([exe, "mcp", "add", "--scope", "user", NAME, "--", "python3", str(MCP_PATH)],
                       capture_output=True, text=True, timeout=60)
    _say(rows, "added" if p.returncode == 0 else "fail", f"{t['client']} MCP",
         "user scope" if p.returncode == 0 else (p.stderr or p.stdout).strip()[:200])


CODEX_BLOCK = re.compile(r"\n?\[mcp_servers\.local-forge\]\n(?:(?!\[)[^\n]*\n?)*")


def _mcp_codex(t: dict, rows: list, dry: bool, remove: bool):
    cfg = t["config"]
    text = cfg.read_text(encoding="utf-8") if cfg.exists() else ""
    block = f'\n[mcp_servers.{NAME}]\ncommand = "python3"\nargs = [{json.dumps(str(MCP_PATH))}]\n'
    has = CODEX_BLOCK.search(text)
    if remove:
        if has:
            if not dry:
                _backup(cfg)
                cfg.write_text(CODEX_BLOCK.sub("\n", text), encoding="utf-8")
            _say(rows, "removed", f"{t['client']} MCP", str(cfg))
        return
    if has and has.group(0).strip() == block.strip():
        _say(rows, "ok", f"{t['client']} MCP", str(cfg))
        return
    new = (CODEX_BLOCK.sub("\n", text) if has else text).rstrip("\n") + "\n" + block
    if not dry:
        _backup(cfg)
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(new, encoding="utf-8")
    _say(rows, "added", f"{t['client']} MCP", str(cfg))


def setup(home: pathlib.Path | None = None, dry: bool = False, remove: bool = False, use_cli: bool = True) -> list[dict]:
    home = home or pathlib.Path.home()
    rows: list[dict] = []
    setup_bin(home, rows, dry, remove)
    found = 0
    for t in _targets(home):
        present = any(d.exists() for d in t["detect"]) or (use_cli and shutil.which(t["bin"]))
        if not present:
            _say(rows, "skip", t["client"], "not installed")
            continue
        found += 1
        setup_commands(t, rows, dry, remove)
        if t["mcp"] == "opencode":
            _mcp_opencode(t, rows, dry, remove)
        elif t["mcp"] == "claude":
            _mcp_claude(t, rows, dry, remove, use_cli)
        else:
            _mcp_codex(t, rows, dry, remove)
    if not found:
        _say(rows, "warn", "clients", "no OpenCode, T3 Code, Claude Code or Codex found; the CLI still works on its own")
    return rows


MARK = {"ok": "  ok ", "added": "  +  ", "removed": "  -  ", "skip": "  .  ", "warn": "  !  ", "fail": "FAIL "}


def cmd_setup(args) -> int:
    rows = setup(dry=args.dry_run, remove=args.remove)
    if getattr(args, "json", False):
        print(json.dumps(rows, ensure_ascii=False))
    else:
        print(f"[setup] forge at {HERE}" + ("  (dry run, nothing changed)" if args.dry_run else ""))
        for r in rows:
            print(f"{MARK.get(r['status'], '     ')}{r['what']:<34} {r['detail']}")
        if not args.remove:
            print("\nNext: local-forge doctor, then /forge <your idea> in your coding agent.")
    return 1 if any(r["status"] == "fail" for r in rows) else 0


def add_parser(sub):
    p = sub.add_parser("setup", help="Install the command, slash commands and MCP server for OpenCode, T3 Code, Claude Code and Codex")
    p.add_argument("--dry-run", action="store_true", help="Show what would change")
    p.add_argument("--remove", action="store_true", help="Undo the setup")
    p.add_argument("--json", action="store_true")
    p.set_defaults(auto_handler=cmd_setup)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="forge-setup")
    s = ap.add_subparsers()
    add_parser(s)
    a = ap.parse_args(["setup", *sys.argv[1:]])
    sys.exit(a.auto_handler(a))
