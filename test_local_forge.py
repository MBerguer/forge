"""Unit tests for local-forge gates: fake-pass detection, stack gate, smoke command.
Run: python3 test_local_forge.py"""
import importlib.util, pathlib
HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("lf", HERE / "local_forge.py")
lf = importlib.util.module_from_spec(spec); spec.loader.exec_module(lf)
import tempfile
R = pathlib.Path(tempfile.mkdtemp()); results = []
def check(name, cond): results.append((name, bool(cond)))

# fake-pass detector: flags skip/unreachable, leaves real results alone
check("flags server not reachable", lf.find_fake_pass("  ~ GET /x (server not reachable — test structure verified)"))
check("flags skipped count", lf.find_fake_pass("Tests: 0 passed, 4 skipped"))
check("flags no tests collected", lf.find_fake_pass("collected 0 items\nno tests ran"))
check("ignores real pass", lf.find_fake_pass("Tests: 12 passed, 0 failed") is None)
check("ignores clean output", lf.find_fake_pass("ok\nALL_OK") is None)

# stack gate: exit 0 with a fake pass must fail
fake_stack = {"id": "t", "gate": [("echo '  ~ case (server not reachable)'", lambda r: True)]}
ok, out = lf.run_gate(R, fake_stack)
check("gate fails on fake pass", not ok and "did not really run" in out)
clean_stack = {"id": "t", "gate": [("echo 'ALL_OK'", lambda r: True)]}
check("gate passes on clean output", lf.run_gate(R, clean_stack)[0])
failing_stack = {"id": "t", "gate": [("exit 2", lambda r: True)]}
check("gate fails on nonzero exit", not lf.run_gate(R, failing_stack)[0])
skipped_cond = {"id": "t", "gate": [("exit 2", lambda r: False)]}
check("gate skips command when condition is false", lf.run_gate(R, skipped_cond)[0])

# smoke command: stored, empty ignored, used only at acceptance
lf.save_smoke_cmd(R, "")
check("empty smoke not saved", lf.load_smoke_cmd(R) == "")
lf.save_smoke_cmd(R, "exit 3")
check("smoke stored", lf.load_smoke_cmd(R) == "exit 3")
check("smoke not run on node gate", lf.run_gate(R, clean_stack, include_smoke=False)[0])
check("smoke fails acceptance", not lf.run_gate(R, clean_stack, include_smoke=True)[0])
lf.save_smoke_cmd(R, "echo entry-ok")
check("smoke passes acceptance", lf.run_gate(R, clean_stack, include_smoke=True)[0])

# validation still works with the stack id argument
check("trivial verify rejected", lf.validate_plan_tasks([{"id":"T1","verify_cmd":"true"}], "go"))

# weak verify and test-runner rule
check("weak verify: only grep/test -f", lf.is_weak_verify("test -f src/a.js && grep -q foo src/a.js"))
check("real verify is not weak", not lf.is_weak_verify("node --check src/a.js && node --test tests/a.test.js"))
check("node -e one-liner rejected", lf.validate_plan_tasks([{"id":"T1","verify_cmd":"node -e \"require('./a')\""}], "node"))
check("node --test accepted", not lf.validate_plan_tasks([{"id":"T1","verify_cmd":"node --test tests/a.test.js"}], "node"))
check("cargo test accepted", not lf.validate_plan_tasks([{"id":"T1","verify_cmd":"cargo check && cargo test store::"}], "rust"))
check("go one-liner without go test rejected", lf.validate_plan_tasks([{"id":"T1","verify_cmd":"go build ./..."}], "go"))
check("fake-pass ignores '# skipped 0'", lf.find_fake_pass("# pass 3\n# skipped 0\n# todo 0") is None)

# ownership, dependency context, attempt diff, and the worker loop with a scripted LLM
import subprocess, json as _json
W = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && git commit -q --allow-empty -m init", shell=True, cwd=W)
check("write outside files_owned refused", "outside this task" in lf.exec_tool(W, "write_file", {"path": "x.py", "content": "1"}, allowed={"calc.py"}))
check("write inside files_owned allowed", lf.exec_tool(W, "write_file", {"path": "calc.py", "content": "1"}, allowed={"calc.py"}).startswith("Wrote"))
(W / "dep.py").write_text("def real_name():\n    return 1\n")
dep_tasks = [{"id": "T1", "files_owned": ["dep.py"]}, {"id": "T2", "depends_on": ["T1"], "files_owned": ["calc.py"]}]
check("dependency context shows dep code", "real_name" in lf.dependency_context(W, dep_tasks, dep_tasks[1]))
check("attempt diff includes new files", "calc.py" in lf.capture_attempt_diff(W))
(W / "calc.py").unlink(); (W / "dep.py").unlink()

def tc(i, path, content):
    return {"id": f"c{i}", "type": "function", "function": {"name": "write_file", "arguments": _json.dumps({"path": path, "content": content})}}
script = [
    [tc(1, "other.py", "x=1"), tc(2, "calc.py", "def add(a, b):\n    return a - b\n")],
    [tc(3, "calc.py", "def add(a, b):\n    return a + b\n")],
    [tc(4, "calc.py", "never reached")],
]
seen = []
def fake_llm(api_url, model, messages, tools=None, max_tokens=0, retries=0):
    seen.append(messages[-1]["content"] if messages[-1]["role"] == "user" else "")
    calls = script[len(seen) - 1]
    return {"content": "", "tool_calls": calls}, "tool_calls", {"prompt_tokens": 1, "completion_tokens": 1}, 0.0
lf.call_llm = fake_llm
(W / ".forge").mkdir(exist_ok=True); (W / ".forge" / "CONTRACT.md").write_text("add(a,b)")
task = {"id": "T9", "title": "add", "description": "add two numbers", "files_owned": ["calc.py"],
        "verify_cmd": "python3 -B -c \"import calc; assert calc.add(2, 3) == 5\""}
ok, out = lf.execute_worker_node(W, "x", "m", task)
check("worker passes after fix", ok)
check("worker stopped early after 2 turns", len(seen) == 2)
check("worker got verify feedback after a bad edit", "verify_cmd after your edits: FAIL" in seen[1])
check("out-of-scope file was not written", not (W / "other.py").exists())

# failure diagnosis
check("diag interface", lf.diagnose_failure("TypeError: photo is not a function") == "interface_mismatch")
check("diag missing dep", lf.diagnose_failure("Error: Cannot find module 'sharp'") == "missing_dependency")
check("diag relative module is verify", lf.diagnose_failure("Error: Cannot find module './src/x'") == "verify_broken")
check("diag timeout", lf.diagnose_failure("TIMEOUT: command exceeded 120s") == "timeout")
check("diag gate", lf.diagnose_failure("PROJECT GATE FAILED (node):\n...") == "gate")
check("diag rust", lf.diagnose_failure("error[E0425]: cannot find function `foo`") == "interface_mismatch")
check("diag default logic", lf.diagnose_failure("AssertionError: 4 != 5") == "logic")
check("diagnosis text has hint", lf.with_diagnosis("is not a function").startswith("DIAGNOSIS: interface_mismatch."))

# per-endpoint API key
import os
os.environ["FORGE_ARCHITECT_API_URL"] = "https://arch.example/v1"; os.environ["FORGE_ARCHITECT_API_KEY"] = "k1"
os.environ.pop("FORGE_API_KEY", None)
check("architect key only on architect url", lf.llm_headers("https://arch.example/v1").get("Authorization") == "Bearer k1"
      and "Authorization" not in lf.llm_headers("http://127.0.0.1:1234/v1"))
for k in ("FORGE_ARCHITECT_API_URL", "FORGE_ARCHITECT_API_KEY"):
    os.environ.pop(k)

# full run_loop with a scripted LLM: acceptance fails, a fix round is planned, worker fixes, acceptance passes
A = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && git commit -q --allow-empty -m init", shell=True, cwd=A)
(A / "requirements.txt").write_text("")
(A / "app.py").write_text("def ok():\n    return False\n")
lf.save_stack(A, "python")
lf.save_smoke_cmd(A, "python3 -B -c \"import app; assert app.ok()\"")
(A / ".forge" / "CONTRACT.md").write_text("app.ok() returns True")
lf.save_tasks(A, {"milestone": 1, "tasks": [{"id": "T1", "title": "app", "description": "", "depends_on": [], "files_owned": ["app.py"],
               "verify_cmd": "python3 -B -m unittest", "depth": 0, "status": "done", "attempts": 1, "max_attempts": 3}]})
subprocess.run("git add -A && git commit -q -m base", shell=True, cwd=A)
calls = {"arch": 0, "worker": 0}
def scripted(api_url, model, messages, tools=None, max_tokens=0, retries=0):
    if tools:
        calls["worker"] += 1
        writes = [tc(10, "app.py", "def ok():\n    return True\n"),
                  tc(11, "test_app.py", "import unittest, app\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(app.ok())\n")]
        return {"content": "", "tool_calls": writes}, "tool_calls", {}, 0.0
    calls["arch"] += 1
    arr = [{"title": "make ok true", "description": "ok() returns True", "files_owned": ["app.py", "test_app.py"],
            "verify_cmd": "python3 -B -m unittest test_app"}]
    return {"content": _json.dumps(arr)}, "stop", {}, 0.0
lf.call_llm = scripted
lf.run_loop(A, "x", "m", "m", max_hours=0.2, max_depth=1, continuous=False)
final = lf.load_tasks(A)
evs = [_json.loads(l)["event"] for l in (A / ".forge" / "events.jsonl").read_text().splitlines()]
check("acceptance failed first, then passed", evs.count("acceptance") == 2)
check("one fix round planned", final.get("fix_round") == 1 and any(t["id"] == "F1-T1" and t["status"] == "done" for t in final["tasks"]))
check("architect called once, worker once", calls == {"arch": 1, "worker": 1})

# ---- one-prompt front door: intake, supervisor decisions, supervisor end to end, MCP
import sys as _sys, os as _os
_os.environ["FORGE_HOME"] = tempfile.mkdtemp()
_sys.modules["local_forge"] = lf
_sys.path.insert(0, str(HERE))
import forge_auto as fa
check("hours: '24 horas'", fa.prompt_hours("hacelo en go, 24 horas") == 24)
check("hours: range takes max", fa.prompt_hours("una iteracion de 15-30 horas") == 30)
check("hours: none", fa.prompt_hours("en go") is None)
KR = pathlib.Path(tempfile.mkdtemp())
(KR / "pretty").mkdir(); (KR / "pretty" / "IDEA.md").write_text("# Mitame — Track Your Looks\n\nBackend: Node.js or Python\n")
lf.call_llm = lambda *a, **k: ({"content": "not json at all"}, "stop", {}, 0.0)   # model fails: rules must still work
cfg = fa.intake("reimplementá mitame desde cero en go", KR)
check("intake: go from prompt", cfg["stack"] == "go")
check("intake: reuses the mitame idea", cfg["reuse_idea_from"] == "pretty" and "Track Your Looks" in cfg["idea_md"])
check("intake: stack written into idea", "- Stack: go" in cfg["idea_md"])
check("intake: default budget and continuous", cfg["hours"] == 24 and cfg["continuous"] is True)
lf.call_llm = lambda *a, **k: ({"content": '{"project_name":"todo-api","stack":"rust","hours":3,"continuous":false,"idea_md":"# Todo"}'}, "stop", {}, 0.0)
cfg2 = fa.intake("una api de tareas", KR)
check("intake: model fields used when prompt is silent", cfg2["stack"] == "rust" and cfg2["hours"] == 3 and cfg2["project_name"] == "todo-api")
cfg3 = fa.intake("una api de tareas en python, 10h", KR)
check("intake: prompt beats model", cfg3["stack"] == "python" and cfg3["hours"] == 10)
C0 = {"restarts": 0, "unblocks": 0, "accept_retries": 0}
check("decide: done", fa.decide(0, C0)[0] == "finish")
check("decide: blocked retries", fa.decide(2, C0)[0] == "restart_unblock" and fa.decide(2, {**C0, "unblocks": 2})[0] == "finish")
check("decide: acceptance gets one more set", fa.decide(3, C0)[0] == "restart_reset_fix" and fa.decide(3, {**C0, "accept_retries": 1})[0] == "finish")
check("decide: crash restarts then gives up", fa.decide(1, C0)[0] == "restart" and fa.decide(-9, {**C0, "restarts": 8})[0] == "finish")
check("decide: lock waits", fa.decide(5, C0)[0] == "wait")

# supervisor end to end on a finished, green python project: one run, exit 0, state finished
S = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && git commit -q --allow-empty -m init", shell=True, cwd=S)
(S / "requirements.txt").write_text(""); (S / "tests").mkdir()
(S / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
lf.save_stack(S, "python")
lf.save_tasks(S, {"milestone": 1, "tasks": [{"id": "T1", "title": "x", "description": "", "depends_on": [], "files_owned": [],
               "verify_cmd": "python3 -m pytest -q", "depth": 0, "status": "done", "attempts": 1, "max_attempts": 3}]})
r = subprocess.run([_sys.executable, str(HERE / "local_forge.py"), "supervise", "--dir", str(S), "--hours", "0.2"],
                   capture_output=True, text=True, timeout=300)
sup = _json.loads((S / ".forge" / "supervisor.json").read_text())
check("supervisor: finished after an accepted run", r.returncode == 0 and sup["state"] == "finished" and sup["last_decision"] == "finish: accepted")

# supervisor self-heal: the first run crashes on a broken tasks.json, the file gets fixed during the backoff,
# the supervisor restarts the run and finishes. This is the crash -> restart path with a real child process.
X = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && git commit -q --allow-empty -m init", shell=True, cwd=X)
(X / "requirements.txt").write_text(""); (X / "tests").mkdir()
(X / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
lf.save_stack(X, "python")
good = {"milestone": 1, "tasks": [{"id": "T1", "title": "x", "description": "", "depends_on": [], "files_owned": [],
        "verify_cmd": "python3 -m pytest -q", "depth": 0, "status": "done", "attempts": 1, "max_attempts": 3}]}
broken = {"milestone": 1, "tasks": [{"id": "T1", "title": "x"}]}   # no status: the run crashes with KeyError
lf.save_tasks(X, broken)
sp = subprocess.Popen([_sys.executable, str(HERE / "local_forge.py"), "supervise", "--dir", str(X), "--hours", "0.2"],
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env={**_os.environ, "FORGE_BACKOFF_BASE": "6"})
import time as _t
t_end = _t.time() + 120
while _t.time() < t_end:
    st = _json.loads((X / ".forge" / "supervisor.json").read_text()) if (X / ".forge" / "supervisor.json").exists() else {}
    if st.get("restarts") == 1:
        lf.save_tasks(X, good)
        break
    _t.sleep(0.5)
sp.wait(timeout=180)
st = _json.loads((X / ".forge" / "supervisor.json").read_text())
check("supervisor: restarts after a crash and finishes", st["state"] == "finished" and st["restarts"] == 1 and st["last_decision"] == "finish: accepted")

# in-place mode: empty repo on main gets a work branch, old forge state is archived, long prompts keep the user's words
IDEA_TXT = ("/ Tengo esta idea que quiero hacer en go:\n\nMitame (track your looks) es una app para guardar tus looks (uñas, pelo, labios y ropa) "
            "con foto y un checklist de un toque, y ver después lo que normalmente no ves: cuánto gastás por mes, cuánto te dura cada manicura, "
            "qué peinado o color te queda mejor y cuándo te toca el próximo retoque. Para manicuras y peluqueras, la misma app funciona como ficha de clienta.\n\n11/29")
lf.call_llm = lambda *a, **k: ({"content": '{"project_name":"mitame","stack":"node","idea_md":"- photos\\n- checklist","hours":5}'}, "stop", {}, 0.0)
cfgL = fa.intake(IDEA_TXT, KR)
check("long prompt: go wins over model's node", cfgL["stack"] == "go")
check("long prompt: no reuse, user's words kept", cfgL["reuse_idea_from"] is None and "checklist de un toque" in cfgL["idea_md"] and not cfgL["idea_md"].startswith("# /"))
check("long prompt: model notes appended", "Expanded notes" in cfgL["idea_md"])
Hd = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q -b main && touch LICENSE && git add LICENSE && git commit -q -m init && mkdir -p .forge && echo '{}' > .forge/tasks.json", shell=True, cwd=Hd)
ok, br = fa.prepare_here(Hd, "mitame-go", force=False)
check("here: branch created from main", ok and br == "forge/mitame-go" and subprocess.run("git branch --show-current", shell=True, cwd=Hd, capture_output=True, text=True).stdout.strip() == br)
check("here: old .forge archived", not (Hd / ".forge").exists() and any(p.name.startswith(".forge-archive-") for p in Hd.iterdir()))
check("here: forge runtime files ignored", ".forge/*.log" in (Hd / ".gitignore").read_text())
(Hd / "main.go").write_text("package main\n")
check("here: refuses a folder with code", fa.prepare_here(Hd, "x", force=False)[0] is False)
# rollback keeps .forge state
R2 = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && mkdir .forge && echo v1 > .forge/tasks.json && echo a > a.txt && git add -A && git commit -q -m c", shell=True, cwd=R2)
(R2 / ".forge" / "tasks.json").write_text("v2"); (R2 / "a.txt").write_text("changed")
lf.git_rollback_working_tree(R2)
check("rollback reverts code, keeps .forge", (R2 / "a.txt").read_text().strip() == "a" and (R2 / ".forge" / "tasks.json").read_text() == "v2")

# MCP handshake and a status call
mcp = subprocess.Popen([_sys.executable, str(HERE / "forge_mcp.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "forge_status", "arguments": {}}}]
out, _ = mcp.communicate("\n".join(_json.dumps(x) for x in reqs) + "\n", timeout=120)
resp = [_json.loads(l) for l in out.splitlines() if l.strip()]
check("mcp: initialize", resp[0]["result"]["serverInfo"]["name"] == "local-forge")
check("mcp: four tools", {t["name"] for t in resp[1]["result"]["tools"]} == {"forge_start", "forge_status", "forge_stop", "forge_resume"})
check("mcp: status call returns JSON", resp[2]["result"]["isError"] is False and resp[2]["result"]["content"][0]["text"].lstrip().startswith("["))

for name, ok in results:
    print(("PASS " if ok else "FAIL ") + name)
print(f"{sum(o for _, o in results)}/{len(results)} passed")
