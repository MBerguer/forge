"""Unit tests for local-forge gates: fake-pass detection, stack gate, smoke command.
Run: python3 test_local_forge.py"""
import importlib.util, pathlib
HERE = pathlib.Path(__file__).resolve().parent
import os as _os0, tempfile as _tf0
_os0.environ["FORGE_HOME"] = _tf0.mkdtemp()  # tests never touch the real registry or lessons
# http.server calls socket.getfqdn() before it listens. On GitHub's macOS runners that reverse DNS lookup takes
# longer than the serve timeouts, so the test servers seem dead. Child pythons of the tests skip the lookup.
_site = _tf0.mkdtemp()
open(_os0.path.join(_site, "sitecustomize.py"), "w").write(
    "import socket\nsocket.getfqdn = lambda name='': name if name and name not in ('0.0.0.0', '::') else 'localhost'\n")
_os0.environ["PYTHONPATH"] = _os0.pathsep.join(p for p in (_site, _os0.environ.get("PYTHONPATH", "")) if p)
spec = importlib.util.spec_from_file_location("lf", HERE / "local_forge.py")
lf = importlib.util.module_from_spec(spec); spec.loader.exec_module(lf)
import tempfile
R = pathlib.Path(tempfile.mkdtemp()); results = []
def check(name, cond): results.append((name, bool(cond)))
def _safe(fn):
    """An exception in one test is a FAIL with its traceback; the other tests still run."""
    try:
        return bool(fn())
    except Exception:
        import traceback; traceback.print_exc(); return False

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
check("diag cd to missing dir is verify", lf.diagnose_failure("/bin/sh: line 0: cd: /root/app: No such file or directory") == "verify_broken")
_R = pathlib.Path(tempfile.mkdtemp())
check("localize: drops cd outside project", lf.localize_cmd("cd /root/mitame && go vet ./... && go test ./...", _R) == "go vet ./... && go test ./..."
      and lf.localize_cmd("cd /app; npm test", _R) == "npm test")
check("localize: keeps relative and in-project cd", lf.localize_cmd("cd web && npm test", _R) == "cd web && npm test"
      and lf.localize_cmd(f"cd {_R} && make", _R) == f"cd {_R} && make")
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
# Self-repair: diagnosis from evidence, the Architect as fallback, re-plan, planner lessons
check("signature ignores numbers and temp paths", lf.error_signature("FAIL at /tmp/abc123/x.go:12 in 0.31s")
      == lf.error_signature("FAIL at /tmp/zz9/x.go:40 in 1.02s") and lf.error_signature("a") != lf.error_signature("b"))
check("evidence: same error after code changed is stuck", lf.evidence_kind("weird failure", ("s", "f1"), ("s", "f2")) == "stuck")
check("evidence: unchanged code stays unknown", lf.evidence_kind("weird failure", ("s", "f1"), ("s", "f1")) is None)
check("evidence: known pattern wins", lf.evidence_kind("TypeError: x is not a function", ("s", "f1"), ("s", "f2")) == "interface_mismatch")
_G = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && git -c user.email=t@t -c user.name=t commit -q --allow-empty -m init", shell=True, cwd=_G)
(_G / "impl.py").write_text("import sys; sys.exit(1)\n")
_bad = "touch made-by-check.txt; cd /nonexistent-forge-dir && python3 impl.py"
_rc, _o, _e = lf.run_sh(_bad, _G)
check("stuck proof: same error without the code", lf.same_error_without_code(_G, _bad, lf.error_signature((_o + "\n" + _e).strip()))
      and (_G / "impl.py").exists() and not subprocess.run("git stash list", shell=True, cwd=_G, capture_output=True, text=True).stdout)
_rc, _o, _e = lf.run_sh("python3 impl.py; echo code-ran; exit 1", _G)
check("stuck proof: a different error without the code is not stuck",
      not lf.same_error_without_code(_G, "python3 impl.py; echo code-ran; exit 1", lf.error_signature((_o + "\n" + _e).strip()))
      and (_G / "impl.py").exists())
_orig_llm = lf.call_llm
lf.call_llm = lambda *a, **k: ({"content": '{"kind": "verify_broken"}'}, None, {}, 0)
check("classify: unknown error goes to the Architect", lf.classify_failure("u", "m", {"verify_cmd": "x"}, "strange") == "verify_broken")
lf.call_llm = lambda *a, **k: ({"content": '{"kind": "banana"}'}, None, {}, 0)
check("classify: invalid answer falls back to logic", lf.classify_failure("u", "m", {"verify_cmd": "x"}, "strange") == "logic")
lf.call_llm = lambda *a, **k: ({"content": '{"lesson": "Run check commands from the project root and never cd to an absolute path."}'}, None, {}, 0)
_rule = lf.learn_planner_lesson("u", "m", {"title": "t"}, "cd /root/x && go test", "go test ./...", "cd: no such file")
check("planner lesson saved and shown to the Architect", _rule and "never cd to an absolute path" in lf.planner_lessons())
_RP = pathlib.Path(tempfile.mkdtemp()); (_RP / ".forge").mkdir(); (_RP / ".forge" / "CONTRACT.md").write_text("c")
lf.call_llm = lambda *a, **k: ({"content": '[{"title":"a","description":"d","verify_cmd":"true"},{"title":"b","description":"d","verify_cmd":"true"}]'}, None, {}, 0)
_tk = [{"id": "T1", "title": "x", "description": "d", "depends_on": [], "files_owned": [], "verify_cmd": "false", "depth": 2,
        "status": "blocked", "attempts": 3, "max_attempts": 3, "last_error": "e"},
       {"id": "T2", "title": "y", "description": "d", "depends_on": ["T1"], "files_owned": [], "verify_cmd": "true", "depth": 0,
        "status": "pending", "attempts": 0, "max_attempts": 3}]
_ids = lf.replan_blocked(_RP, "u", "m", _tk)
check("replan: blocked node gets a new approach", _ids == ["T1"] and _tk[0]["status"] == "split"
      and [t["status"] for t in _tk[1:3]] == ["pending", "pending"] and _tk[1]["depth"] == 2)
check("replan: dependents wait for the new approach", _tk[-1]["id"] == "T2" and _tk[-1]["depends_on"] == [_tk[2]["id"]])
lf.call_llm = _orig_llm
check("decide: re-plan after retries while time is left", fa.decide(2, {**C0, "unblocks": 2, "hours_left": 5})[0] == "restart_replan"
      and fa.decide(2, {**C0, "unblocks": 2, "hours_left": 0.4})[0] == "finish"
      and fa.decide(2, {**C0, "unblocks": 2, "replans": 3, "hours_left": 5})[0] == "finish")
# QA and harness: program name in run_cli args, AppTest without run_cmd, run_cmd derived by the Architect
_CP = pathlib.Path(tempfile.mkdtemp()); (_CP / ".forge").mkdir()
(_CP / "tool.py").write_text("import sys; print('ARGS=' + ' '.join(sys.argv[1:]))\n")
(_CP / ".forge" / "gate.json").write_text('{"cli_cmd": "python3 tool.py"}')
lf.fq.install_harness(_CP)
(_CP / "acceptance" / "test_cli.py").write_text(
    "import unittest\nfrom _forge_harness import run_cli\n"
    "class T(unittest.TestCase):\n"
    "    def test_with_name(self):\n        self.assertIn('ARGS=add x', run_cli('tool.py add x')[1])\n"
    "    def test_without_name(self):\n        self.assertIn('ARGS=add x', run_cli('add x')[1])\n")
(_CP / "store.py").write_text("import os, sys\np = os.path.join(os.environ['DATA_DIR'], 'n')\n"
    "n = int(open(p).read()) if os.path.exists(p) else 0\nif sys.argv[1:] == ['add']: open(p, 'w').write(str(n + 1))\nprint(n)\n")
(_CP / "acceptance" / "test_state.py").write_text(
    "import unittest, _forge_harness as h\n"
    "class S(unittest.TestCase):\n"
    "    def _run(self, a):\n        h.CLI_CMD = 'python3 store.py'; h._PROG = 'store.py'; return h.run_cli(a)[1].strip()\n"
    "    def test_a_add_then_count(self):\n        self._run('add'); self._run('add'); self.assertEqual(self._run('count'), '2')\n"
    "    def test_b_isolated(self):\n        self.assertEqual(self._run('count'), '0')\n")
_ar = lf.fq.run_acceptance(_CP)
check("harness: run_cli drops a repeated program name, keeps data within a test, isolates tests",
      _ar["passed"] == 4 and _ar["total"] == 4)
check("qa: AppTest rejected when there is no run_cmd",
      lf._check_test_file("acceptance/test_h.py", "from _forge_harness import AppTest\nclass A(AppTest):\n    def test_x(self): pass\n", {"cli_cmd": "x"})
      and not lf._check_test_file("acceptance/test_h.py", "from _forge_harness import AppTest\nclass A(AppTest):\n    def test_x(self): pass\n", {"run_cmd": "x"}))
(_CP / ".forge" / "SPEC.md").write_text("The `serve` command exposes GET /api/v1/looks on $PORT.")
_orig_llm = lf.call_llm
lf.call_llm = lambda *a, **k: ({"content": '{"run_cmd": "PORT=8080 go run ./cmd/app serve"}'}, None, {}, 0)
check("run_cmd derived for a plan with HTTP routes", lf.ensure_run_cmd(_CP, "u", "m") == "go run ./cmd/app serve"
      and lf.load_gate(_CP)["cli_cmd"] == "python3 tool.py")
lf.call_llm = _orig_llm
# Integration check: acceptance flat while tasks pass
check("stall: 4 tasks with no gain", lf.acceptance_stalled([0, 0, 0, 0], 56, 0))
check("stall: progress is not a stall", not lf.acceptance_stalled([0, 1, 2, 3], 56, 0) and not lf.acceptance_stalled([0, 0, 0, 1], 56, 0))
check("stall: waits a full window after a check", not lf.acceptance_stalled([0, 0, 0, 0, 0, 0], 56, 4)
      and lf.acceptance_stalled([0, 0, 0, 0, 0, 0, 0, 0], 56, 4))
check("stall: all passing is done", not lf.acceptance_stalled([5, 5, 5, 5], 5, 0))
_fo = "FAIL: test_list (t.T.test_list)\nTraceback...\n  File x\nAssertionError: 1 != 0\nERROR: setUpClass (t.H)\nRuntimeError: app exited"
check("failing summary keeps names and first errors", "test_list" in lf.failing_summary(_fo) and "AssertionError: 1 != 0" in lf.failing_summary(_fo))
_IP = pathlib.Path(tempfile.mkdtemp()); (_IP / ".forge").mkdir(); (_IP / ".forge" / "CONTRACT.md").write_text("c")
_st = {"tasks": [{"id": "T1", "title": "store", "status": "done"}, {"id": "T2", "title": "ui", "status": "pending", "depends_on": ["T1"]}]}
_orig_llm = lf.call_llm
lf.call_llm = lambda *a, **k: ({"content": '{"cause": "product", "why": "list is never routed in main", "tasks": [{"title": "Route list and serve in main", "description": "d", "files_owned": ["cmd/app/main.go"], "verify_cmd": "cd /root/app && go build ./..."}]}'}, None, {}, 0)
check("integration: product cause adds a task before pending work",
      lf.integration_check(_IP, "u", "m", {"id": "go", "rules": ""}, _st, _fo, 1) == "product"
      and [t["id"] for t in _st["tasks"]] == ["T1", "I1-T1", "T2"] and _st["tasks"][1]["verify_cmd"] == "go build ./...")
lf.call_llm = lambda *a, **k: ({"content": '{"cause": "none", "why": "the http tasks are still pending"}'}, None, {}, 0)
check("integration: none changes nothing", lf.integration_check(_IP, "u", "m", {"id": "go", "rules": ""}, _st, _fo, 2) == "none"
      and len(_st["tasks"]) == 3)
lf.call_llm = _orig_llm
# Exit codes survive trailing cleanup; the probe shows what the real product says
_sh = lambda c: subprocess.run(lf.keep_exit_code(c), shell=True, capture_output=True).returncode
check("exit code: cleanup after a failing check keeps the failure", _sh('false; rm -rf "/tmp/forge-none-x"') == 1
      and _sh("false; echo $?") == 1 and _sh("false || true") == 1 and _sh("true; rm -f /tmp/forge-none-y") == 0)
check("exit code: quoted semicolons are left alone", lf.keep_exit_code('python3 -c "import a; a.f()"') == 'python3 -c "import a; a.f()"')
check("exit code: applied to every verify", "__forge_rc" in lf.localize_cmd('go test ./...; rm -rf "$D"', pathlib.Path(tempfile.mkdtemp())))
_PP = pathlib.Path(tempfile.mkdtemp()); (_PP / ".forge").mkdir()
(_PP / "cli.py").write_text("import sys\nif sys.argv[1:2] == ['add']: print('ok')\nelse: sys.exit('unknown subcommand ' + sys.argv[1])\n")
(_PP / ".forge" / "gate.json").write_text('{"cli_cmd": "python3 cli.py"}')
lf.fq.install_harness(_PP)
(_PP / "acceptance" / "test_p.py").write_text("from _forge_harness import run_cli\ndef test_a(): run_cli('cli.py add x')\ndef test_b(): run_cli('list --all')\n")
_pr = lf.probe_product(_PP)
check("probe: runs each subcommand the tests use and shows the real error",
      "python3 cli.py add x\n-> exit 0" in _pr and "unknown subcommand list" in _pr)
_DP = pathlib.Path(tempfile.mkdtemp()); (_DP / ".forge").mkdir()
(_DP / ".forge" / "tasks.json").write_text('{"tasks":[{"status":"done"},{"status":"split"},{"status":"done"},{"status":"blocked"}]}')
check("supervisor: counts done tasks for progress", fa.done_count(_DP) == 2)
(_DP / ".forge" / "events.jsonl").write_text('{"event": "acceptance_progress", "passed": 3}\n{"event": "task_done"}\n{"event": "acceptance_progress", "passed": 7}\n')
check("supervisor: best acceptance score from events", fa.best_acceptance(_DP) == 7)
check("decide: acceptance gets one more set", fa.decide(3, C0)[0] == "restart_reset_fix" and fa.decide(3, {**C0, "accept_retries": 1})[0] == "finish")
check("decide: crash restarts then gives up", fa.decide(1, C0)[0] == "restart" and fa.decide(-9, {**C0, "restarts": 8})[0] == "finish")
check("decide: lock waits", fa.decide(5, C0)[0] == "wait")

# A tiny fake LLM server: the supervisor waits for /models before each run, and CI machines have no LLM.
import http.server as _hs, threading as _th
class _Models(_hs.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        b = _json.dumps({"data": [{"id": "stub-model"}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
_llm = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _Models)
_th.Thread(target=_llm.serve_forever, daemon=True).start()
_os.environ["FORGE_API_URL"] = _os.environ["FORGE_ARCHITECT_API_URL"] = f"http://127.0.0.1:{_llm.server_address[1]}/v1"

# supervisor end to end on a finished, green python project: one run, exit 0, state finished
S = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && git commit -q --allow-empty -m init", shell=True, cwd=S)
(S / "requirements.txt").write_text(""); (S / "tests").mkdir()
(S / "tests" / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n")
lf.save_stack(S, "python")
lf.save_tasks(S, {"milestone": 1, "tasks": [{"id": "T1", "title": "x", "description": "", "depends_on": [], "files_owned": [],
               "verify_cmd": "python3 -m unittest discover -s tests", "depth": 0, "status": "done", "attempts": 1, "max_attempts": 3}]})
r = subprocess.run([_sys.executable, str(HERE / "local_forge.py"), "supervise", "--dir", str(S), "--hours", "0.2"],
                   capture_output=True, text=True, timeout=300)
sup = _json.loads((S / ".forge" / "supervisor.json").read_text())
check("supervisor: finished after an accepted run", r.returncode == 0 and sup["state"] == "finished" and sup["last_decision"] == "finish: accepted")

# supervisor self-heal: the first run crashes on a broken tasks.json, the file gets fixed during the backoff,
# the supervisor restarts the run and finishes. This is the crash -> restart path with a real child process.
X = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && git commit -q --allow-empty -m init", shell=True, cwd=X)
(X / "requirements.txt").write_text(""); (X / "tests").mkdir()
(X / "tests" / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n")
lf.save_stack(X, "python")
good = {"milestone": 1, "tasks": [{"id": "T1", "title": "x", "description": "", "depends_on": [], "files_owned": [],
        "verify_cmd": "python3 -m unittest discover -s tests", "depth": 0, "status": "done", "attempts": 1, "max_attempts": 3}]}
broken = {"milestone": 1, "tasks": [{"id": "T1", "title": "x"}]}   # no status: the run crashes with KeyError
lf.save_tasks(X, broken)
(X / ".forge" / "supervisor.json").write_text('{"restarts": 8}')  # an old supervisor used the crash budget: a new one starts at 0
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

# ---- quality layer: black-box harness against a real app, lessons, QA writer, plan review, proactive split
import forge_quality as fq
AP = pathlib.Path(tempfile.mkdtemp())
(AP / ".forge").mkdir()
(AP / "app.py").write_text(
    "import json, os, http.server\n"
    "store = os.path.join(os.environ.get('DATA_DIR', '.'), 'items.json')\n"
    "class H(http.server.BaseHTTPRequestHandler):\n"
    "    def log_message(self, *a): pass\n"
    "    def _send(self, code, obj):\n"
    "        b = json.dumps(obj).encode(); self.send_response(code); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b)\n"
    "    def do_GET(self):\n"
    "        items = json.load(open(store)) if os.path.exists(store) else []\n"
    "        self._send(200, {'ok': True, 'data': items})\n"
    "    def do_POST(self):\n"
    "        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))\n"
    "        if 'title' not in body: return self._send(400, {'ok': False})\n"
    "        items = json.load(open(store)) if os.path.exists(store) else []\n"
    "        items.append(body); json.dump(items, open(store, 'w')); self._send(200, {'ok': True, 'data': body})\n"
    "http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()\n")
(AP / ".forge" / "gate.json").write_text(_json.dumps({"run_cmd": "python3 app.py"}))
fq.install_harness(AP)
(AP / "acceptance" / "test_items.py").write_text(
    "from _forge_harness import AppTest\n"
    "class Items(AppTest):\n"
    "    def test_create_and_list(self):\n"
    "        s, b = self.app.post('/api/items', {'title': 'a'}); self.assertEqual(s, 200)\n"
    "        s, b = self.app.get('/api/items'); self.assertEqual(b['data'][0]['title'], 'a')\n"
    "    def test_missing_title_is_400(self):\n"
    "        s, b = self.app.post('/api/items', {}); self.assertEqual(s, 400)\n")
ar = fq.run_acceptance(AP)
check("harness: real app passes 2/2", ar["ok"] and ar["passed"] == 2 and ar["total"] == 2)
(AP / "acceptance" / "test_more.py").write_text(
    "import unittest\nfrom _forge_harness import AppTest\nclass More(AppTest):\n"
    "    def test_wrong(self):\n        s, b = self.app.get('/api/items'); self.assertEqual(s, 201)\n"
    "    @unittest.skip('later')\n    def test_skipped(self):\n        pass\n")
ar = fq.run_acceptance(AP)
check("harness: a failure and a skip both count as not passed", not ar["ok"] and ar["total"] == 4 and ar["passed"] == 2)
(AP / ".forge" / "gate.json").write_text(_json.dumps({"run_cmd": "python3 -c 'import sys; sys.exit(3)'"}))
ar = fq.run_acceptance(AP)
check("harness: app that cannot start fails every test", not ar["ok"] and ar["passed"] == 0)
check("QA check: unknown harness method rejected", "run_cmd" in (lf._check_test_file("acceptance/test_r.py",
      "from _forge_harness import AppTest\nclass R(AppTest):\n    def test_a(self):\n        self.app.run_cmd('x')\n") or ""))
(AP / ".forge" / "gate.json").write_text(_json.dumps({"run_cmd": "python3 redir.py"}))
(AP / "redir.py").write_text(
    "import os, http.server\n"
    "class H(http.server.BaseHTTPRequestHandler):\n"
    "    def log_message(self, *a): pass\n"
    "    def do_GET(self):\n"
    "        self.send_response(302); self.send_header('Location', 'https://example.invalid/x'); self.end_headers()\n"
    "http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()\n")
for f in (AP / "acceptance").glob("test_*.py"):
    f.unlink()
(AP / "acceptance" / "test_redir.py").write_text(
    "from _forge_harness import AppTest\nclass R(AppTest):\n    def test_302(self):\n        s, b = self.app.get('/abc')\n"
    "        self.assertEqual(s, 302)\n        self.assertEqual(self.app.headers['location'], 'https://example.invalid/x')\n")
fq.install_harness(AP)
check("harness: redirects not followed, headers exposed", fq.run_acceptance(AP)["ok"])
(AP / ".forge" / "gate.json").write_text(_json.dumps({"run_cmd": "python3 -c 'import sys; sys.exit(3)'"}))
ar = fq.run_acceptance(AP)
check("harness: tests that never ran still count in the total", ar["total"] == 1 and ar["passed"] == 0)
check("lessons: add, dedupe, load", fq.add_lesson("go", "Always close http response bodies with defer.")
      and not fq.add_lesson("go", "always close HTTP response bodies, with defer") and fq.load_lessons("go") == ["Always close http response bodies with defer."])
check("validate: tasks cannot own acceptance/", lf.validate_plan_tasks([{"id": "T1", "files_owned": ["acceptance/test_x.py"], "verify_cmd": "go test ./x/..."}], "go"))

# full plan with scripted roles: architect plans, reviewer sends it back once, architect fixes, QA writes tests
PL = pathlib.Path(tempfile.mkdtemp())
plan_v = {"spec_md": "# S", "contract_md": "GET /api/items", "run_cmd": "python3 app.py", "cli_cmd": "", "smoke_cmd": "",
          "tasks": [{"id": "T1", "title": "server", "description": "d", "depends_on": [], "files_owned": ["app.py", "tests/test_app.py"],
                     "verify_cmd": "python3 -m pytest -q tests/test_app.py", "complexity": 9}]}
calls2 = {"plan": 0, "review": 0, "qa": 0, "split": 0, "areas": 0}
bad_qa = {"files": [{"path": "acceptance/test_api.py", "content": "def broken(:\n"}]}
good_qa = {"files": [{"path": "acceptance/test_api.py", "content": "from _forge_harness import AppTest\nclass A(AppTest):\n    def test_list(self):\n        s, b = self.app.get('/api/items')\n        self.assertEqual(s, 200)\n"}]}
def roles(api_url, model, messages, tools=None, max_tokens=0, retries=0):
    sysm = messages[0]["content"]
    if "strict reviewer" in sysm:
        calls2["review"] += 1
        return {"content": _json.dumps({"issues": ["The idea asks for search and no task builds it."] if calls2["review"] == 1 else []})}, "stop", {}, 0.0
    if "QA lead" in sysm:
        calls2["areas"] += 1
        return {"content": _json.dumps({"areas": [{"name": "items", "features": "list items"}, {"name": "search", "features": "search items"}]})}, "stop", {}, 0.0
    if "QA engineer" in sysm:
        calls2["qa"] += 1
        return {"content": _json.dumps(bad_qa if calls2["qa"] == 1 else good_qa)}, "stop", {}, 0.0
    if "Decomposition Specialist" in sysm:
        calls2["split"] += 1
        return {"content": _json.dumps([{"title": "a", "description": "a", "files_owned": ["app.py"], "verify_cmd": "python3 -m pytest -q tests"},
                                        {"title": "b", "description": "b", "files_owned": ["tests/test_app.py"], "verify_cmd": "python3 -m pytest -q tests"}])}, "stop", {}, 0.0
    calls2["plan"] += 1
    return {"content": _json.dumps(plan_v)}, "stop", {}, 0.0
lf.call_llm = roles
lf.run_plan(PL, "x", "m", "# Items\nA list of items with search.", stack_override="python")
evs2 = [_json.loads(l) for l in (PL / ".forge" / "events.jsonl").read_text().splitlines()]
check("plan review: sent back once, accepted on the second try", calls2["plan"] == 2 and [e["issues"] for e in evs2 if e["event"] == "spec_reviewed"] == [1, 0])
check("QA: one file per area, retried a broken file", calls2["areas"] == 1 and calls2["qa"] == 3
      and (PL / "acceptance" / "test_items.py").exists() and (PL / "acceptance" / "test_search.py").exists()
      and (PL / "acceptance" / "_forge_harness.py").exists())
check("QA: baseline saved with every test", set(fq.load_baseline(PL)) == {"acceptance/test_items.py", "acceptance/test_search.py"})
# nobody but QA may shrink the suite: a file that lost a test comes back, a stray test file goes away
(PL / "acceptance" / "test_items.py").write_text("import unittest\nclass A(unittest.TestCase):\n    def test_help(self):\n        pass\n")
(PL / "acceptance" / "test_extra.py").write_text("import unittest\nclass B(unittest.TestCase):\n    def test_x(self):\n        pass\n")
restored = fq.guard_acceptance(PL)
check("guard: shrunk file restored, stray file removed", sorted(restored) == ["acceptance/test_extra.py", "acceptance/test_items.py"]
      and "test_list" in (PL / "acceptance" / "test_items.py").read_text() and not (PL / "acceptance" / "test_extra.py").exists())
old_t = "class A:\n    def test_a(self):\n        self.assertEqual(1, 1)\n    def test_b(self):\n        self.assertTrue(1)\n"
check("weakens: dropped test", "test_b" in (fq.weakens(old_t, "class A:\n    def test_a(self):\n        self.assertEqual(1, 1)\n") or ""))
check("weakens: fewer assertions", "fewer" in (fq.weakens(old_t, "class A:\n    def test_a(self):\n        pass\n    def test_b(self):\n        self.assertTrue(1)\n") or ""))
check("weakens: corrected body is fine", fq.weakens(old_t, old_t.replace("1, 1", "2, 2")) is None)
# QA review cannot drop tests: the revision is refused and the file stays
lf.call_llm = lambda *a, **k: ({"content": _json.dumps({"files": [{"path": "acceptance/test_items.py", "content":
    "from _forge_harness import AppTest\nclass A(AppTest):\n    def test_other(self):\n        self.assertTrue(True)\n"}]})}, "stop", {}, 0.0)
check("review: weakening revision refused", lf.review_acceptance_tests(PL, "x", "m", "FAIL") == 0
      and "test_list" in (PL / "acceptance" / "test_items.py").read_text())
check("gate.json keeps run_cmd", lf.load_gate(PL).get("run_cmd") == "python3 app.py")
check("plan keeps complexity", lf.load_tasks(PL)["tasks"][0]["complexity"] == 9)
# proactive split: run_loop splits the complexity-9 task before any worker turn
def roles_then_stop(api_url, model, messages, tools=None, max_tokens=0, retries=0):
    if tools:
        raise RuntimeError("stop after split")  # we only want to see the split happen first
    return roles(api_url, model, messages, tools, max_tokens, retries)
lf.call_llm = roles_then_stop
try:
    lf.run_loop(PL, "x", "m", "m", max_hours=0.05, max_depth=2, continuous=False)
except RuntimeError:
    pass
st2 = lf.load_tasks(PL)["tasks"]
check("proactive split before any attempt", calls2["split"] == 1 and st2[0]["status"] == "split" and st2[0]["attempts"] == 0 and len(st2) == 3)

check("run_cmd: harness env stripped", lf.sanitize_cmd("PORT=8080 DB_PATH=:memory: go run ./cmd/server") == "go run ./cmd/server"
      and lf.sanitize_cmd("export PORT=3000; node src/server.js") == "node src/server.js")
# bench scoring reads a finished project
bm = fa.bench_metrics(PL, 12.3)
check("bench metrics: counts splits and spec rounds", bm["splits"] == 1 and bm["spec_rounds"] == 2 and bm["minutes"] == 12.3 and bm["accepted"] is False)

# setup wires the CLI, slash commands and MCP into a fake home, idempotent, and undoes itself
import forge_setup as fs
FH = pathlib.Path(tempfile.mkdtemp())
(FH / ".config" / "opencode").mkdir(parents=True)
(FH / ".config" / "opencode" / "opencode.json").write_text('{"model": "x", "mcp": {"other": {"type": "local"}}}')
(FH / ".codex").mkdir()
(FH / ".codex" / "config.toml").write_text('model = "y"\n\n[mcp_servers.other]\ncommand = "z"\n')
rows = fs.setup(FH, use_cli=False)
oc = _json.loads((FH / ".config" / "opencode" / "opencode.json").read_text())
cx = (FH / ".codex" / "config.toml").read_text()
check("setup: CLI link, OpenCode and Codex commands", (FH / ".local" / "bin" / "local-forge").resolve() == fs.LF_PATH
      and (FH / ".config" / "opencode" / "commands" / "forge.md").exists() and (FH / ".codex" / "prompts" / "forge-status.md").exists())
check("setup: MCP added, other servers kept", oc["mcp"]["local-forge"]["command"][1] == str(fs.MCP_PATH) and "other" in oc["mcp"]
      and "[mcp_servers.local-forge]" in cx and "[mcp_servers.other]" in cx and oc["model"] == "x")
check("setup: Claude skipped when absent", any(r["what"] == "Claude Code" and r["status"] == "skip" for r in rows))
rows2 = fs.setup(FH, use_cli=False)
check("setup: second run changes nothing", not [r for r in rows2 if r["status"] == "added"]
      and (FH / ".codex" / "config.toml").read_text().count("[mcp_servers.local-forge]") == 1)
fs.setup(FH, remove=True, use_cli=False)
oc = _json.loads((FH / ".config" / "opencode" / "opencode.json").read_text())
cx = (FH / ".codex" / "config.toml").read_text()
check("setup --remove: undone, others kept", "local-forge" not in oc["mcp"] and "other" in oc["mcp"] and "local-forge" not in cx
      and "[mcp_servers.other]" in cx and not (FH / ".local" / "bin" / "local-forge").exists()
      and not (FH / ".config" / "opencode" / "commands" / "forge.md").exists())

# Wiring: code that defines a command the running program never reaches
import tempfile as _tf
WR = pathlib.Path(_tf.mkdtemp(prefix="forge-wire-"))
(WR / "main.py").write_text('import sys\nif __name__ == "__main__":\n    c = sys.argv[1]\n'
                            '    if c in ("add", "list"):\n        print("ok")\n    else:\n'
                            '        print(f"app: unknown command \\"{c}\\""); sys.exit(1)\n')
(WR / "old").mkdir()
(WR / "old" / "cli.py").write_text('CMDS = {"add": 1, "list": 2, "serve": 3}\n')
dup = "def helper_function_one():\n    return compute_the_value(1)\ndef helper_function_two():\n    return compute_the_value(2)\n"
(WR / "util.py").write_text(dup)
(WR / "old" / "util.py").write_text(dup)
lf.save_gate_fields(WR, cli_cmd="python3 main.py")
probe = "$ python3 main.py add x\n-> exit 0: ok\n$ python3 main.py serve\n-> exit 1: app: unknown command \"serve\""
rep, unw, files = lf.wiring_report(WR, probe)
check("wiring: finds the unreachable command", unw == ["serve"] and "old/cli.py" in rep and "main.py" in files)
check("wiring: shows the entry point", "Entry point main.py" in rep)
check("wiring: flags twin files", "old/util.py and util.py" in rep)
check("wiring: no report when all commands are known", lf.wiring_report(WR, "$ python3 main.py add\n-> exit 0: ok")[0] == "")
miss = lf.check_wired(WR, ["serve"])
check("check_wired: catches the unknown command", miss and miss.startswith("NOT WIRED") and lf.diagnose_failure(miss) == "unwired")
check("check_wired: passes a wired command", lf.check_wired(WR, ["add", "list"]) is None)
check("unwired: no split", "unwired" in lf.NO_SPLIT)
check("unwired: argparse and click shapes", lf.unwired_commands("error: argument cmd: invalid choice: 'serve'") == ["serve"]
      and lf.unwired_commands("Error: No such command 'serve'.") == ["serve"])
lf.save_gate_fields(WR, wired="add serve")
check("gate: a wired command that breaks fails the gate", not lf.run_gate(WR, clean_stack)[0])
lf.save_gate_fields(WR, wired="add")
check("gate: wired commands still known pass", lf.run_gate(WR, clean_stack)[0])

_u = lf.unique_ids([{"id": "F1-T1", "depends_on": []}, {"id": "F1-T2", "depends_on": ["F1-T1"]}],
                   [{"id": "F1-T1"}, {"id": "F1-T1r2"}])
check("unique_ids: renames taken IDs and their deps", [x["id"] for x in _u] == ["F1-T1r3", "F1-T2"] and _u[1]["depends_on"] == ["F1-T1r3"])

# Serving: a server that ignores $PORT
SV = pathlib.Path(_tf.mkdtemp(prefix="forge-serve-"))
import socket as _sock
with _sock.socket() as _s:
    _s.bind(("127.0.0.1", 0)); _fixed = _s.getsockname()[1]
(SV / "server.py").write_text(
    "import http.server, os, sys\n"
    f"port = int(os.environ['PORT']) if 'good' in sys.argv else {_fixed}\n"
    "http.server.HTTPServer(('127.0.0.1', port), http.server.BaseHTTPRequestHandler).serve_forever()\n")
lf.save_gate_fields(SV, run_cmd="python3 server.py")
_m = lf.check_serves(SV, timeout=30)
check("check_serves: catches a fixed port", _m and f"listens on port {_fixed}" in _m and lf.diagnose_failure(_m) == "not_serving")
_f = lf.product_faults(SV, f"$ python3 server.py\n-> {_m}")
check("product_faults: server fault gets a task title and evidence", "listen on the port in $PORT" in _f["title"]
      and "SERVER" in _f["report"] and "server.py" in _f["files"])
_t = lf.apply_faults({"id": "F1-T1", "description": "x"}, _f)
check("product_faults: shows the exact lines with the wrong port", f"server.py:2:" in _f["report"])
check("apply_faults: the task must prove it serves", _t.get("must_serve"))
check("apply_faults: the task may edit the files the evidence names", "server.py" in _t["files_owned"])
lf.save_gate_fields(SV, run_cmd="python3 server.py good")
check("check_serves: passes a server on $PORT", lf.check_serves(SV, timeout=30) is None)
lf.save_gate_fields(SV, serves="yes")
check("gate: passes while the server listens on $PORT", lf.run_gate(SV, clean_stack)[0])
lf.save_gate_fields(SV, run_cmd="python3 server.py")
check("gate: fails when the server stops using $PORT", not lf.run_gate(SV, clean_stack)[0])
check("not_serving: no split", "not_serving" in lf.NO_SPLIT)

_kids = [{"id": "a", "files_owned": ["x.go"]}, {"id": "b", "files_owned": []}]
lf.inherit_proof({"evidence": "E", "must_serve": True, "files_owned": ["cli/root.go"]}, _kids)
check("inherit_proof: children keep evidence, files and the final check", all(k["evidence"] == "E" and "cli/root.go" in k["files_owned"] for k in _kids)
      and _kids[1].get("must_serve") and not _kids[0].get("must_serve"))
check("apply_faults: evidence has its own field", "NOT SERVING" in _t.get("evidence", ""))

_acc = ("ERROR: test_list (test_cli.TestCli.test_list)\nTraceback\nAssertionError: 1 != 0\n"
        "ERROR: setUpClass (test_http.TestHttp)\nRuntimeError: app exited\nFAIL: test_add (test_cli.TestCli.test_add)\nAssertionError: x\n")
_fb = lf.fallback_fix_tasks(_acc)
check("fallback fixes: one task per failing acceptance file, biggest first", [x["title"] for x in _fb] ==
      ["Make the acceptance tests in acceptance/test_cli.py pass", "Make the acceptance tests in acceptance/test_http.py pass"]
      and "-p test_cli.py" in _fb[0]["verify_cmd"] and "test_list" in _fb[0]["description"])
check("workers never write acceptance/", lf.exec_tool(WR, "write_file", {"path": "acceptance/test_x.py", "content": "x"}).startswith("ERROR"))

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

# ---- v0.5.9: zero tests, writing verifies, rollback, build output, green build, acceptance verdict
cargo0 = "running 0 tests\ntest result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 2 filtered out; finished in 0.00s\n" * 2
cargo1 = cargo0 + "running 1 test\ntest result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
check("zero tests: cargo filter matched nothing", lf.no_tests_ran(cargo0) is not None)
check("zero tests: cargo with one real test passes", lf.no_tests_ran(cargo1) is None)
check("zero tests: go -run matched nothing", lf.no_tests_ran("testing: warning: no tests to run\nok  \tex/store\t0.2s [no tests to run]\n") is not None)
check("zero tests: go real run passes", lf.no_tests_ran("ok  \tex/store\t0.2s\n") is None)
check("zero tests: node --test 0", lf.no_tests_ran("# tests 0\n# pass 0\n") is not None)
check("writing verify: heredoc", lf.writes_files("mkdir -p src && cat > src/a.rs <<'EOF'\nfn a(){}\nEOF\ncargo test") is not None)
check("writing verify: redirect into a source file", lf.writes_files("echo x > src/lib.rs && cargo test") is not None)
check("writing verify: 2>&1, /dev/null and comparisons are fine",
      lf.writes_files("cargo test store 2>&1 >/dev/null; [ $? -eq 0 ] && python3 -c 'assert 3 > 2'") is None)
check("validate: verify that writes files is refused",
      any("writes files" in i for i in lf.validate_plan_tasks([{"id": "T1", "verify_cmd": "cat > src/a.rs <<'E'\nE\ncargo test a"}], "rust")))
G = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q && echo a > f.txt && mkdir -p target && echo bin > target/app && git add -A && git commit -q -m init",
               shell=True, cwd=G)
(G / "f.txt").write_text("staged change\n"); subprocess.run("git add f.txt", shell=True, cwd=G)
(G / "f.txt").write_text("staged then edited\n")
lf.git_rollback_working_tree(G)
check("rollback: staged edits are reverted too", (G / "f.txt").read_text() == "a\n" and not lf.tree_dirty(G))
check("ignores: tracked target/ leaves git", lf.ensure_ignores(G, "rust") == ["target/"]
      and "target/" in (G / ".gitignore").read_text()
      and not subprocess.run("git ls-files target", shell=True, cwd=G, capture_output=True, text=True).stdout.strip()
      and (G / "target" / "app").exists())
B = pathlib.Path(tempfile.mkdtemp())
subprocess.run("git init -q", shell=True, cwd=B)
(B / "requirements.txt").write_text(""); (B / "bad.py").write_text("def x(:\n")
subprocess.run("git add -A && git commit -q -m bad", shell=True, cwd=B)
lf.save_stack(B, "python")
bstate = {"tasks": [{"id": "T2", "title": "next", "status": "pending", "depends_on": [], "files_owned": []}]}
fix = lf.ensure_green_build(B, lf.resolve_stack(B), bstate)
check("green build: a broken commit gets a build fix first", fix is not None and bstate["tasks"][0]["id"] == "B1"
      and fix["files_owned"] == ["bad.py"] and "bad.py" in fix["evidence"])
check("green build: no second build fix while one is pending", lf.ensure_green_build(B, lf.resolve_stack(B), bstate) is None)
# acceptance verdict, with a scripted acceptance runner
V = pathlib.Path(tempfile.mkdtemp()); (V / "acceptance").mkdir()
(V / "acceptance" / "test_a.py").write_text("class A:\n    def test_one(self): pass\n    def test_two(self): pass\n")
_orig_run_acc = fq.run_acceptance
fq.run_acceptance = lambda root, timeout=0: {"ok": False, "passed": 1, "total": 2, "out": "FAIL: test_two (test_a.A.test_two)\n", "restored": []}
check("passing ids parsed", lf.passing_tests(V, fq.run_acceptance(V)) == {"test_a::test_one"})
_, err = lf.acceptance_verdict(V, {"id": "X"}, {"acc_pass": ["test_a::test_two"], "acc_hist": [1], "acc_fp": lf.acc_fingerprint(V)})
check("verdict: a test that passed before and fails now is a regression", err.startswith("ACCEPTANCE REGRESSION") and "test_a::test_two" in err)
_, err = lf.acceptance_verdict(V, {"id": "X", "raise_above": 1}, {"acc_pass": ["test_a::test_one"], "acc_hist": [1]})
check("verdict: closing a fix round needs a higher score", err.startswith("ACCEPTANCE DID NOT MOVE"))
_, err = lf.acceptance_verdict(V, {"id": "X", "raise_above": 0}, {"acc_pass": ["test_a::test_one"], "acc_hist": [0]})
check("verdict: a higher score closes the round", err == "")
fq.run_acceptance = _orig_run_acc
child = [{"id": "c1"}, {"id": "c2"}]; lf.inherit_proof({"raise_above": 3}, child)
check("python gate compiles root files", subprocess.run(lf.STACKS["python"]["gate"][0][0], shell=True, cwd=B, capture_output=True).returncode != 0)
SB = pathlib.Path(tempfile.mkdtemp()); (SB / ".forge").mkdir()
(SB / ".forge" / "tasks.json").write_text(_json.dumps({"tasks": [{"id": "T5", "status": "blocked", "last_error": "error at line 12"}]}))
_s1 = fa.blocked_signature(SB)
(SB / ".forge" / "tasks.json").write_text(_json.dumps({"tasks": [{"id": "T5", "status": "blocked", "last_error": "error at line 40"}]}))
check("supervisor: same block on the same error has the same signature", _s1 and _s1 == fa.blocked_signature(SB))
check("output trims dropped", lf.localize_cmd("cargo test --lib db 2>&1 | tail -3 && [ $? -eq 0 ]", G) == "cargo test --lib db 2>&1 && [ $? -eq 0 ]"
      and lf.drop_output_trims("go test ./x | head -n 20") == "go test ./x")
check("zero tests: cargo error with no test result", lf.no_tests_ran("error: no library targets found in package `x`", "cargo test --lib db") is not None)
RO = pathlib.Path(tempfile.mkdtemp()); (RO / "src" / "models").mkdir(parents=True)
(RO / "src" / "main.rs").write_text("mod server;\nfn main() {}\n"); (RO / "src" / "server.rs").write_text("")
(RO / "src" / "models" / "mod.rs").write_text("pub mod customer;\n"); (RO / "src" / "models" / "customer.rs").write_text("")
(RO / "src" / "db.rs").write_text("")
check("rust orphans: undeclared files found", lf.rust_orphans(RO) == ["src/db.rs", "src/models/mod.rs"])
(RO / "src" / "main.rs").write_text("mod server;\npub mod models;\nmod db;\nfn main() {}\n")
check("rust orphans: none once declared", lf.rust_orphans(RO) == [])
check("split keeps raise_above on the last child", child[-1].get("raise_above") == 3 and "raise_above" not in child[0])

def test_bin_env_finds_built_programs():
    import tempfile, subprocess
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "target" / "debug").mkdir(parents=True)
    exe = d / "target" / "debug" / "myprog"
    exe.write_text("#!/bin/sh\necho built-ok\n"); exe.chmod(0o755)
    rc, out, _ = lf.run_sh("myprog", d)
    assert rc == 0 and "built-ok" in out, out
    assert "target/debug" in fq.bin_env(d)["PATH"].split(":")[0]
    assert "os.environ[\"PATH\"]" in fq.HARNESS
    return True
results.append(("bin_env_finds_built_programs", _safe(test_bin_env_finds_built_programs)))


def test_check_serves_expands_port():
    import tempfile, json
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir()
    (d / ".forge" / "gate.json").write_text(json.dumps({"run_cmd": "python3 -m http.server --bind 127.0.0.1 $PORT"}))
    msg = lf.check_serves(d, timeout=20)
    assert msg is None, msg
    return True
results.append(("check_serves expands $PORT in run_cmd", _safe(test_check_serves_expands_port)))


def test_harness_accepts_list_args_and_data_dir():
    import tempfile, json, subprocess, sys
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir()
    (d / ".forge" / "gate.json").write_text(json.dumps({"cli_cmd": "echo"}))
    fq.install_harness(d)
    code = ("import sys,unittest; sys.path.insert(0,'acceptance'); from _forge_harness import run_cli\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        rc,out=run_cli(['a b','--data-dir',self.data_dir]); assert rc==0 and 'a b' in out and 'forge-cli-' in out, out\n"
            "unittest.main(argv=['x'])\n")
    p = subprocess.run([sys.executable, "-c", code], cwd=str(d), capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return True
results.append(("harness accepts list args and self.data_dir", _safe(test_harness_accepts_list_args_and_data_dir)))


def test_stall_and_stale_rounds():
    plan = [{"id": f"T{i}", "status": "done" if i <= 3 else "pending", "depends_on": []} for i in range(1, 11)]
    assert not lf.stall_matters([0, 0, 0, 0], plan)          # 3/10 built, 0 passing: features are still coming
    assert lf.stall_matters([1, 1, 1, 1], plan)              # something passed and then stopped
    plan2 = [dict(t, status="done") if int(t["id"][1:]) <= 5 else t for t in plan]
    assert lf.stall_matters([0, 0, 0, 0], plan2)             # half the plan built and still 0
    tasks = [{"id": "I1-T2", "status": "pending", "depends_on": []}, {"id": "I1-T1", "status": "done", "depends_on": []},
             {"id": "I2-T1", "status": "pending", "depends_on": ["I1-T2"]}, {"id": "T4", "status": "pending", "depends_on": ["I1-T2"]}]
    assert lf.drop_stale_rounds(tasks, 2) == ["I1-T2"]
    assert [t["id"] for t in tasks] == ["I1-T1", "I2-T1", "T4"] and tasks[2]["depends_on"] == []
    return True
results.append(("stall waits for the plan; a new fix round drops stale ones", _safe(test_stall_and_stale_rounds)))


def test_routes_claimed_and_checked():
    import tempfile, json
    t = {"title": "Implement POST /calls webhook and GET /outbox", "description": "Also GET /calls/{id} and `PATCH /ros/:id`, POST /sms."}
    assert lf.claimed_routes(t) == ["POST /calls", "GET /outbox", "POST /sms"], lf.claimed_routes(t)
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir(); (d / "www").mkdir(); (d / "www" / "here").write_text("x")
    (d / ".forge" / "gate.json").write_text(json.dumps({"run_cmd": "python3 -m http.server --bind 127.0.0.1 --directory www $PORT"}))
    miss = lf.unrouted(d, ["GET /here", "GET /missing"], timeout=20)
    assert miss == ["GET /missing -> 404"], miss
    assert lf.match_failure(lf.route_report(miss, ["src/main.rs"])) == "not_routed"
    assert lf.MAIN_MARK.search("#[tokio::main]\nasync fn main() {}")
    return True
results.append(("routes a task claims must answer on the real server", _safe(test_routes_claimed_and_checked)))


def test_runtime_files_leave_git():
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir()
    lf.run_sh("git init -q && git config user.email t@t && git config user.name t", d)
    for f in ("supervisor.json", "run-sup-01.log", "forge.lock", "tasks.json"):
        (d / ".forge" / f).write_text("{}")
    lf.run_sh("git add -A && git commit -qm init", d)
    lf.ensure_ignores(d, "rust")
    _, out, _ = lf.run_sh("git ls-files .forge", d)
    assert out.split() == [".forge/tasks.json"], out
    assert (d / ".forge" / "supervisor.json").exists()
    return True
results.append(("forge runtime files leave git, tasks.json stays", _safe(test_runtime_files_leave_git)))


def test_gate_keeps_routes():
    import tempfile, json
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir(); (d / "www").mkdir(); (d / "www" / "a").write_text("x")
    (d / ".forge" / "gate.json").write_text(json.dumps({"run_cmd": "python3 -m http.server --bind 127.0.0.1 --directory www $PORT"}))
    lf.mark_routed(d, ["GET /a"])
    ok, _ = lf.run_gate(d, {"id": "none", "gate": []})
    assert ok
    (d / "www" / "a").unlink()
    ok, out = lf.run_gate(d, {"id": "none", "gate": []})
    assert not ok and "NOT ROUTED" in out and "GET /a" in out, out
    return True
results.append(("gate fails when a route that answered is gone", _safe(test_gate_keeps_routes)))


def test_split_folds_check_only_children():
    kids = [{"id": "R1.1", "title": "Register routes in main.rs", "verify_cmd": "cargo check", "files_owned": ["src/main.rs"], "depends_on": []},
            {"id": "R1.2", "title": "Verify the server answers all routes", "verify_cmd": "cargo test", "files_owned": ["src/routes/mod.rs"], "depends_on": ["R1.1"]}]
    assert lf.merge_check_only(kids) == ["R1.2"]
    assert len(kids) == 1 and kids[0]["verify_cmd"] == "cargo check && cargo test" and "src/routes/mod.rs" in kids[0]["files_owned"]
    parent = {"must_route": ["POST /calls"], "files_owned": []}
    lf.inherit_proof(parent, kids)
    assert kids[0]["must_route"] == ["POST /calls"]
    assert "POST /calls" in lf.proof_text(parent)
    return True
results.append(("split folds check-only children so the proof lands on code", _safe(test_split_folds_check_only_children)))

def test_skeleton_must_serve_and_test_only_widen():
    tasks = [{"id": "T1", "files_owned": []}, {"id": "T2", "files_owned": []}]
    lf.mark_skeleton(tasks, "cargo run -- serve")
    assert tasks[0].get("must_serve") and not tasks[1].get("must_serve")
    lf.mark_skeleton(t2 := [{"id": "T1"}], "")
    assert not t2[0].get("must_serve")
    kids = [{"id": "a", "files_owned": ["src/server.rs"]}, {"id": "b", "files_owned": ["tests/integration_test.rs"]}]
    assert lf.widen_test_only(kids) == ["b"] and "src/server.rs" in kids[1]["files_owned"]
    assert lf.fail_line("running 1 test\nthread 'x' panicked at tests/a.rs:9\nerror: test failed, to rerun") .startswith("thread 'x' panicked")
    return True
results.append(("skeleton must serve, test-only child may fix code, failure reason line", _safe(test_skeleton_must_serve_and_test_only_widen)))


def test_dash_now_status():
    import tempfile, json, forge_dash as fd
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir()
    ev = [{"ts": "2026-12-04T11:00:00Z", "event": "task_started", "id": "T1.3", "title": "Integration test"},
          {"ts": "2026-12-04T11:05:00Z", "event": "task_diagnosed", "id": "T1.3", "kind": "logic", "attempt": 1, "why": "panicked at x"}]
    (d / ".forge" / "events.jsonl").write_text("\n".join(json.dumps(e) for e in ev))
    log = d / ".forge" / "run.log"; log.write_text("  [worker:T1.3] turn=4 dt=3s\n")
    now = __import__("datetime").datetime(2026, 12, 4, 11, 50, tzinfo=__import__("datetime").timezone.utc).timestamp()
    n = fd.now_status(d, {"tasks": [{"id": "T1.3", "attempts": 2, "max_attempts": 3}]}, log, now=now)
    assert "T1.3" in n["text"] and "intento 2 de 3" in n["text"] and "turno 5" in n["text"], n
    assert n["fail"]["why"] == "panicked at x" and n["warn"]
    return True
results.append(("dashboard says what the run is doing now", _safe(test_dash_now_status)))


def test_error_hints():
    e = "error[E0277]: the trait bound `for<'a> Router<AppState>: tower_service::Service<IncomingStream<'a, TcpListener>>` is not satisfied"
    assert "Router<()>" in lf.error_hints(e) and "KNOWN FIX" in lf.with_diagnosis(e, "logic")
    assert lf.error_hints("plain test failure") == ""
    return True
results.append(("known fixes for repeated stack errors", _safe(test_error_hints)))


def test_investigate_follows_the_type():
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp()); (d / "src").mkdir()
    lib = pathlib.Path(tempfile.mkdtemp()) / "registry" / "src" / "idx" / "web-1.0" / "src"; lib.mkdir(parents=True)
    (lib / "serve.rs").write_text("/// Serve a router.\n///\n/// ```\n/// web::serve(l, Router::new()).await;\n/// ```\npub fn serve<M>(l: L, m: M)\nwhere\n    M: Service<Incoming>,\n{}\n")
    (lib / "router.rs").write_text("impl Service<Incoming> for Router<()> {}\n")
    (d / "src" / "server.rs").write_text("pub fn app(s: AppState) -> Router<AppState> {\n    Router::new().with_state(s)\n}\n\nasync fn run(l: L, s: AppState) {\n    web::serve(l, app(s)).await;\n}\n")
    err = ("error[E0277]: the trait bound `Router<AppState>: Service<Incoming>` is not satisfied\n"
           f"   --> src/server.rs:6:19\n   --> {lib}/serve.rs:8:8\n")
    inv = lf.investigate(d, err)
    t = inv["text"]
    assert "src/server.rs:1" in t and "-> Router<AppState>" in t, t
    assert "for Router<()>" in t and "pub fn serve" in t and "web::serve(l, Router::new())" in t, t
    assert inv["files"] == ["src/server.rs"]
    assert inv["targets"] == [{"file": "src/server.rs", "line": 1, "text": "pub fn app(s: AppState) -> Router<AppState> {"}], inv["targets"]
    assert lf.untouched_targets(d, inv["targets"]) and "src/server.rs:1" in lf.target_nudge(inv["targets"])
    (d / "src" / "server.rs").write_text("pub fn app(s: AppState) -> Router {\n    Router::new().with_state(s)\n}\n")
    assert lf.untouched_targets(d, inv["targets"]) == []
    assert lf.investigate(d, "assertion failed: left == right")["text"] == ""
    return True
results.append(("investigation follows the error to the line that makes the wrong type", _safe(test_investigate_follows_the_type)))


def test_investigate_runtime_finds_stubs():
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp()); (d / "src").mkdir(); (d / "tests").mkdir()
    (d / "src" / "server.rs").write_text("pub async fn serve() {\n    // Stub: in production this would be axum::serve(l, app).await\n    drop(app);\n}\n")
    (d / "tests" / "it.rs").write_text("// stub client for the test\n")
    inv = lf.investigate_runtime(d, {"id": "x"}, probe=False)
    assert inv["targets"] == [{"file": "src/server.rs", "line": 2, "text": "// Stub: in production this would be axum::serve(l, app).await"}], inv
    assert "STUBS LEFT" in inv["text"] and inv["files"] == ["src/server.rs"]
    assert lf.investigate_runtime(d, {"id": "x"}, probe=False)["text"]
    (d / "src" / "server.rs").write_text("pub async fn serve() { axum::serve(l, app).await }\n")
    assert lf.investigate_runtime(d, {"id": "x"}, probe=False)["text"] == ""
    return True
results.append(("runtime investigation finds stubs the test depends on", _safe(test_investigate_runtime_finds_stubs)))


def test_product_first_nudge():
    assert "Fix the product there" in lf.test_only_nudge({"tests/integration_test.rs"}, ["src/main.rs"])
    assert lf.test_only_nudge({"tests/integration_test.rs", "src/main.rs"}, ["src/main.rs"]) == ""
    assert lf.test_only_nudge({"tests/a.rs"}, ["tests/a.rs"]) == ""
    assert lf.fail_line("struct CustomerCmd not found in scope\nNOT SERVING: x exited 1") == "NOT SERVING: x exited 1"
    return True
results.append(("a test-only edit is sent back to the product code", _safe(test_product_first_nudge)))


def test_database_files_leave_git():
    import tempfile, subprocess
    d = pathlib.Path(tempfile.mkdtemp())
    subprocess.run("git init -q && git config user.email t@t && git config user.name t", shell=True, cwd=d)
    (d / "app.db").write_bytes(b"x"); (d / "main.rs").write_text("fn main(){}")
    subprocess.run("git add -A && git commit -qm init", shell=True, cwd=d)
    lf.ensure_ignores(d, "rust")
    tracked = subprocess.run("git ls-files", shell=True, cwd=d, capture_output=True, text=True).stdout.split()
    assert "app.db" not in tracked and "main.rs" in tracked and (d / "app.db").exists()
    return True
results.append(("database files leave git and stay on disk", _safe(test_database_files_leave_git)))


def test_owned_file_on_request_and_fake_store():
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "src").mkdir(); (d / "src/db.rs").write_text("pub fn open() {}\n")
    owned = {"src/server.rs"}
    lf.WANTED[id(owned)] = set()
    r1 = lf.exec_tool(d, "write_file", {"path": "src/db.rs", "content": "x"}, allowed=owned)
    assert r1.startswith("ERROR") and "in-memory" in r1
    r2 = lf.exec_tool(d, "write_file", {"path": "src/db.rs", "content": "pub fn open() {}"}, allowed=owned)
    assert r2.startswith("Wrote") and "src/db.rs" in owned
    lf.exec_tool(d, "write_file", {"path": "tests/a_test.rs", "content": "x"}, allowed=owned)
    assert lf.exec_tool(d, "write_file", {"path": "tests/a_test.rs", "content": "x"}, allowed=owned).startswith("ERROR")
    code = "fn a(){ Connection::open_in_memory(); }\n#[cfg(test)]\nmod t { fn b(){ Connection::open_in_memory(); } }\n"
    assert lf.fake_store_lines("src/server.rs", code) == [1]
    assert lf.fake_store_lines("tests/x.rs", code) == []
    w = lf.exec_tool(d, "write_file", {"path": "src/server.rs", "content": code}, allowed=owned)
    assert "WARNING: src/server.rs line 1" in w
    assert any("in-memory store" in h["text"] for h in lf.find_stubs(d))
    return True
results.append(("a product file asked for twice is granted, in-memory stores are flagged", _safe(test_owned_file_on_request_and_fake_store)))


def test_gate_rejects_in_memory_store():
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "src").mkdir()
    (d / "src/db.rs").write_text("pub fn open(p: &str) {}\n")
    (d / "src/server.rs").write_text("fn s(){ let c = Connection::open_in_memory(); }\n")
    stack = {"id": "none", "gate": []}
    ok, out = lf.run_gate(d, stack)
    assert not ok and out.startswith("IN-MEMORY STORE") and "src/server.rs:1:" in out
    assert lf.store_files(d) == ["src/db.rs", "src/server.rs"]
    (d / "src/server.rs").write_text("fn s(){}\n#[cfg(test)]\nmod t { fn b(){ Connection::open_in_memory(); } }\n")
    assert lf.run_gate(d, stack)[0]
    return True
results.append(("the gate fails while product code keeps data in memory", _safe(test_gate_rejects_in_memory_store)))


def test_budget_extension():
    T = lambda i, st: {"id": i, "status": st}
    tasks = [T("T1", "split"), T("T1.1", "done"), T("T1.2", "done"), T("T2", "done"), T("T3", "split"),
             T("T3.1", "done"), T("T3.2", "pending"), T("T4", "pending")]
    assert fa.top_progress(tasks) == (2, 2)
    h, why = fa.extension_hours(tasks, 4.0, gained_tasks=1, gained_acc=0, extensions=0)
    assert h == 4.6 and "2 left" in why
    assert fa.extension_hours(tasks, 4.0, 0, 0, 0)[0] == 0
    assert fa.extension_hours(tasks, 4.0, 0, 3, 0)[0] == 4.6
    assert fa.extension_hours(tasks, 4.0, 1, 0, fa.MAX_EXTENSIONS)[0] == 0
    assert fa.extension_hours([T("T1", "pending")], 3.0, 1, 0, 0) == (6.0, "no top task complete yet, 1 left, a default of 6 h")
    assert fa.extension_hours([T("T1", "done")], 3.0, 1, 0, 0)[0] == 0
    assert fa.extension_hours(tasks, 40.0, 1, 0, 0)[0] == fa.MAX_EXTEND_HOURS
    return True
results.append(("the supervisor extends a used budget while the run makes progress", _safe(test_budget_extension)))


def test_context_compaction_and_task_cap():
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    for i in range(8):
        msgs += [{"role": "assistant", "content": f"step {i}"}, {"role": "tool", "tool_call_id": str(i), "content": "x" * 6000}]
    assert lf.fit_context(msgs, 100000, 1000) == ""
    note = lf.fit_context(msgs, 12000, 2000)
    assert note and lf.est_tokens(msgs) <= int(12000 * 0.9) - 2000
    assert msgs[1]["content"] == "task" and msgs[-2]["content"] == "step 7"
    assert "trimmed to fit the context" in msgs[3]["content"]
    assert lf.task_cap_s(12) == 3600 * 1.5 and lf.task_cap_s(2) == 3600 * 0.75 and lf.task_cap_s(8) == 3600 * 1.2
    import os
    os.environ["FORGE_CTX"] = "16384"; lf._CTX.clear()
    assert lf.loaded_context("http://127.0.0.1:9/v1", "m") == 16384
    del os.environ["FORGE_CTX"]; lf._CTX.clear()
    return True
results.append(("old tool output is compacted to fit the window, a task has a time cap", _safe(test_context_compaction_and_task_cap)))


def test_rejected_options_found_and_checked():
    import tempfile
    t = ("16 call(s): error: unexpected argument '--data-dir' found   (e.g. args: --data-dir /tmp/x item add --name A)\n"
         "3 call(s): error: unrecognized arguments: --format   (e.g. args: item list --format json)\n"
         "1 call(s): Error: unknown flag: --verbose")
    assert lf.unknown_flags(t) == ["--data-dir", "--format", "--verbose"]
    ex = lf.flag_examples(t)
    assert ex["--data-dir"] == ["--data-dir /tmp/x item add --name A"] and "--verbose" not in ex
    assert lf.call_shape("item add --name 'A' --data-dir /t") == "item add --name --data-dir"
    tr = pathlib.Path(tempfile.mkdtemp()) / "t.jsonl"
    tr.write_text('{"args": "item add --data-dir /a", "said": "error: unexpected argument \'--data-dir\' found"}\n'
                  '{"args": "item add --data-dir /b", "said": "error: unexpected argument \'--data-dir\' found"}\n')
    assert lf.flag_examples(t, tr)["--data-dir"] == ["--data-dir /tmp/x item add --name A", "item add --data-dir /a"]
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "src").mkdir(); (d / "src/main.rs").write_text("#[derive(Parser)]\nstruct Cli {}\nfn main() {}\n")
    (d / ".forge").mkdir(); (d / ".forge/CONTRACT.md").write_text("app serve [--data-dir DIR]\n")
    f = lf.product_faults(d, t)
    assert f["flags"] == ["--data-dir", "--format", "--verbose"] and "src/main.rs" in f["files"]
    assert "accept the option" in f["title"] and "CONTRACT says:\napp serve [--data-dir DIR]" in f["report"]
    task = lf.apply_faults({"id": "I1-T1"}, f)
    assert task["must_flags"] and task["flag_examples"]["--format"] == ["item list --format json"]
    assert "accepts the options" in lf.proof_text(task)
    assert lf.quiet("warning: x\n  --> a.rs:1\nerror: unexpected argument '--a' found") == "error: unexpected argument '--a' found"
    import forge_quality as fq
    tr = d / "trace.jsonl"
    tr.write_text('{"args": "a --x 1", "rc": 2, "said": "error: unexpected argument \'--x\' found"}\n' * 3
                  + '{"args": "b", "rc": 1, "said": ""}\n')
    out = fq.cli_errors(tr)
    assert out.splitlines()[0].startswith("3 call(s): error: unexpected argument '--x' found") and "exit 1 with no output" in out
    return True
results.append(("options the program rejects are found in the tests' own calls and checked", _safe(test_rejected_options_found_and_checked)))


def test_entry_point_fault_goes_first():
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "src").mkdir(); (d / "src/main.rs").write_text("#[derive(Parser)]\nstruct Cli {}\nfn main() {}\n")
    (d / ".forge").mkdir()
    saved = lf.fq.acceptance_files, lf.fq.run_acceptance
    try:
        lf.fq.acceptance_files = lambda r: [d / "acceptance/test_x.py"]
        lf.fq.run_acceptance = lambda r: {"passed": 0, "total": 5, "out": "4 call(s): error: unexpected argument '--data-dir' found   (e.g. args: --data-dir /t a list)"}
        state = {"tasks": [{"id": "T1", "status": "done"}, {"id": "T2", "status": "in_progress"}, {"id": "T3", "status": "pending"}]}
        fix = lf.ensure_entry_point(d, {"id": "rust", "gate": []}, state)
        assert fix and [t["id"] for t in state["tasks"]] == ["T1", fix["id"], "T2", "T3"]
        assert fix["must_flags"] == ["--data-dir"] and fix["flag_examples"]["--data-dir"] == ["--data-dir /t a list"]
        assert lf.ensure_entry_point(d, {"id": "rust", "gate": []}, state) is None   # one fix at a time
        lf.fq.run_acceptance = lambda r: {"passed": 5, "total": 5, "out": "OK"}
        assert lf.ensure_entry_point(d, {"id": "rust", "gate": []}, {"tasks": [{"id": "T1", "status": "pending"}]}) is None
    finally:
        lf.fq.acceptance_files, lf.fq.run_acceptance = saved
    return True
results.append(("an entry-point fault the tests show goes before the stuck task", _safe(test_entry_point_fault_goes_first)))


def test_harness_tolerates_own_setup():
    import tempfile, json as j
    import forge_quality as fq
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir(); (d / "acceptance").mkdir()
    (d / "server.py").write_text("import os,http.server\nclass H(http.server.BaseHTTPRequestHandler):\n  def do_GET(s):\n"
                                 "    s.send_response(200);s.end_headers();s.wfile.write(b'ok')\n"
                                 "http.server.HTTPServer(('127.0.0.1',int(os.environ['PORT'])),H).serve_forever()\n")
    (d / ".forge/gate.json").write_text(j.dumps({"run_cmd": "python3 server.py", "cli_cmd": "true"}))
    (d / "acceptance/test_a.py").write_text(
        "from _forge_harness import AppTest\n"
        "class A(AppTest):\n    @classmethod\n    def setUpClass(cls):\n        cls.x = 1\n"
        "    def setUp(self):\n        self.data_dir = '/tmp/mine'\n"
        "    def test_get(self):\n        self.assertEqual(self.data_dir, '/tmp/mine')\n        self.assertEqual(self.app.get('/')[0], 200)\n")
    r = fq.run_acceptance(d)
    assert (r["passed"], r["total"]) == (1, 1), r["out"][-500:]
    return True
results.append(("the harness starts the app and takes data_dir even when a test overrides setup", _safe(test_harness_tolerates_own_setup)))


def test_data_dir_fault_and_split_values():
    import tempfile, json as j
    import forge_quality as fq
    line = "16 call(s): Database error: unable to open database file: /tmp/x/d.db   (e.g. args: item add --data-dir /tmp/x)"
    assert lf.data_dir_fault(line) == (line[:200], "item add --data-dir /tmp/x")
    assert lf.data_dir_fault("all good") is None
    d = pathlib.Path(tempfile.mkdtemp()); (d / "acceptance").mkdir(); (d / ".forge").mkdir()
    (d / "src").mkdir(); (d / "src/db.rs").write_text("fn open() {}\n"); (d / "src/main.rs").write_text("fn main() {}\n")
    f = lf.product_faults(d, line)
    assert f["mkdir"] == "item add --data-dir /tmp/x" and "create the data dir" in f["title"] and "src/db.rs" in f["files"]
    task = lf.apply_faults({"id": "E1"}, f)
    assert task["must_mkdir"] == "item add --data-dir /tmp/x" and "creates its data dir" in lf.proof_text(task)
    (d / "acceptance/test_a.py").write_text('from _forge_harness import run_cli\n'
                                            'run_cli(f"x create --name Acme Motors --tz UTC")\nrun_cli("y --text {v} w")\n')
    tr = d / ".forge/t.jsonl"
    tr.write_text(j.dumps({"args": "", "said": "error: unexpected argument 'Motors' found"}) + "\n")
    assert fq.quote_split_values(d, tr) == ["test_a.py: --name Acme Motors"]
    assert "--name 'Acme Motors' --tz UTC" in (d / "acceptance/test_a.py").read_text()
    assert "{v} w" in (d / "acceptance/test_a.py").read_text()
    assert fq.quote_split_values(d, tr) == []
    return True
results.append(("a missing data dir is a product fault, split test values get quoted", _safe(test_data_dir_fault_and_split_values)))


def test_harness_api_variants_and_failure_groups():
    import tempfile, json as j
    import forge_quality as fq
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir(); (d / "acceptance").mkdir()
    (d / "server.py").write_text("import os,http.server\nclass H(http.server.BaseHTTPRequestHandler):\n  def do_GET(s):\n"
                                 "    s.send_response(200);s.send_header('Content-Type','text/plain');s.end_headers();s.wfile.write(b'{\"id\": 7}')\n"
                                 "http.server.HTTPServer(('127.0.0.1',int(os.environ['PORT'])),H).serve_forever()\n")
    (d / "cli.sh").write_text("printf 'warning: unused\\n  --> src/a.rs:1:1\\n   |\\n\\n   Compiling x v0.1\\n' >&2; echo \"dir=$DATA_DIR\"; echo real err >&2\n")
    (d / ".forge/gate.json").write_text(j.dumps({"run_cmd": "python3 server.py", "cli_cmd": "sh cli.sh"}))
    (d / "acceptance/test_a.py").write_text(
        "from _forge_harness import AppTest, run_cli\n"
        "class A(AppTest):\n"
        "    def test_json_sniffed(self):\n        self.assertEqual(self.app.get('/')[1]['id'], 7)\n"
        "    def test_cli_kwargs(self):\n        rc, out = run_cli(['x'], data_dir='/tmp/given')\n"
        "        self.assertEqual(out, 'dir=/tmp/given\\nreal err\\n')\n"
        "        self.assertEqual(self.app.run_cmd('x', data_dir='/tmp/g2')[1].split()[0], 'dir=/tmp/g2')\n"
        "    def test_fails(self):\n        self.assertEqual(501, 201)\n")
    r = fq.run_acceptance(d)
    assert (r["passed"], r["total"]) == (2, 3), r["out"][-800:]
    assert "WHY THE TESTS FAIL" in r["out"] and "1 test(s): AssertionError: 501 != 201" in r["out"]
    g = fq.failure_groups("TypeError: run_cli() got an unexpected keyword argument 'x'\nTypeError: run_cli() got an unexpected keyword argument 'y'\n")
    assert g.startswith("2 test(s)") and "misuses the harness" in g
    # the quoter reads every literal: values in calls built from several literals and comments with apostrophes
    (d / "acceptance/test_a.py").write_text("# the customer's call\nrun_cli(\n    'c add --name Bob Jones --phone 1 '\n"
                                            "    f'--note x')\nrun_cli(f\"s add --name Jane Smith\")\n")
    tr = d / ".forge/t.jsonl"
    tr.write_text("".join(j.dumps({"said": f"error: unexpected argument '{w}' found"}) + "\n" for w in ("Jones", "Smith")))
    assert fq.quote_split_values(d, tr) == ["test_a.py: --name Bob Jones", "test_a.py: --name Jane Smith"]
    txt = (d / "acceptance/test_a.py").read_text()
    assert '--name "Bob Jones" --phone' in txt and "--name 'Jane Smith'\")" in txt
    return True
results.append(("the harness takes data_dir and run_cmd, sniffs JSON, hides cargo noise, groups failures", _safe(test_harness_api_variants_and_failure_groups)))


def test_sleep_does_not_spend_budget():
    import time as tm, tempfile, os
    import forge_auto as fa
    real_time = tm.time
    try:
        base = lf.awake()
        tm.time = lambda: real_time() + 3600  # the wall clock jumps an hour while the awake clock does not move
        assert lf.slept_s() >= 3599 and abs(lf.awake() - base) < 5
        d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir()
        log = d / "run.log"; log.write_text("x")
        os.utime(log, (real_time(), real_time()))
        assert fa.stalled(d, log, 30)  # an hour of quiet log looks stuck by the wall clock
        assert not fa.stalled(d, log, 30, since=tm.time())  # but the run just woke up
    finally:
        tm.time = real_time
    return True
results.append(("sleep: the budget and the stall timer count only awake time", _safe(test_sleep_does_not_spend_budget)))


def test_acceptance_reference_follows_harness():
    import tempfile
    import forge_quality as fq
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir(); (d / "acceptance").mkdir()
    (d / "acceptance/test_a.py").write_text("import unittest\nclass A(unittest.TestCase):\n    def test_x(self):\n        self.fail('no')\n")
    fq.save_baseline(d)
    state = {"acc_hist": [4], "acc_pass": [], "acc_fp": "measured-with-an-older-harness"}
    ar, err = lf.acceptance_verdict(d, {"id": "T9"}, state)
    assert err == "" and ar["passed"] == 0, err[:300]  # a score from another harness is no reference
    state["acc_fp"], state["acc_pass"] = lf.acc_fingerprint(d), ["test_a::test_x"]
    ar, err = lf.acceptance_verdict(d, {"id": "T9"}, state)
    assert "ACCEPTANCE REGRESSION" in err  # same harness and tests: 4 -> 0 is a real drop
    return True
results.append(("a score measured with another harness or other tests is no regression reference", _safe(test_acceptance_reference_follows_harness)))


def test_green_build_closes_stale_fix():
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp()); (d / ".forge").mkdir()
    state = {"tasks": [{"id": "B2", "status": "blocked", "build_fix": True}, {"id": "T6", "status": "pending"}]}
    real = lf.run_gate
    lf.run_gate = lambda root, stack: (True, "")
    try:
        assert lf.ensure_green_build(d, {"id": "x"}, state) is None
    finally:
        lf.run_gate = real
    assert state["tasks"][0]["status"] == "done"
    return True
results.append(("a build-fix task still open when the build is green gets closed", _safe(test_green_build_closes_stale_fix)))


def test_split_crate_and_stub_handlers():
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp()); (d / "src").mkdir(); (d / ".forge").mkdir()
    (d / "Cargo.toml").write_text('[package]\nname = "dealer-line"\n')
    (d / "src/main.rs").write_text("mod db;\nmod server;\nfn main() {}\n")
    (d / "src/lib.rs").write_text("pub mod db;\npub mod server;\npub mod inbox;\n")
    (d / "src/server.rs").write_text('async fn sms() -> StatusCode {\n    StatusCode::NOT_IMPLEMENTED\n}\n// NOT_IMPLEMENTED in a comment\n')
    rep, files = lf.crate_split(d)
    assert "mod db; mod server" in rep and "inbox" in rep and "use dealer_line::{db, server}" in rep and files == ["src/main.rs", "src/lib.rs"]
    assert lf.stub_handlers(d) == ["src/server.rs:2: StatusCode::NOT_IMPLEMENTED"]
    assert lf.stub_fault(d, "1 test(s): AssertionError: 501 != 201\n") == ("", [])  # one test is not a pattern
    f = lf.product_faults(d, "5 test(s): AssertionError: 501 != 201\n")
    assert "make main.rs use the library crate" in f["title"] and "replace the stub handlers" in f["title"]
    task = lf.apply_faults({"id": "E1"}, f)
    assert task["must_lib"] and task["must_nostub"] and "src/server.rs" in task["files_owned"]
    assert "uses the library crate" in lf.proof_text(task) and "501" in lf.proof_text(task)
    assert lf.product_faults(d, "5 test(s): AssertionError: 501 != 201\n", skip={"must_nostub"})["title"] == \
        "Fix the entry point: make main.rs use the library crate"  # a pending task already covers the stubs
    (d / "src/main.rs").write_text("use dealer_line::{db, server};\nfn main() {}\n")
    assert lf.crate_split(d) == ("", [])
    return True
results.append(("a main.rs that builds its own copy of lib modules, and 501 stubs, are entry-point faults", _safe(test_split_crate_and_stub_handlers)))



def test_no_shadowed_globals():
    import ast
    seen, dup = {}, []
    for node in ast.parse(pathlib.Path(lf.__file__).read_text()).body:
        names = [t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)]
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names = [node.name]
        for n in names:
            if n in seen and n not in ("__version__",):
                dup.append(f"{n} at {seen[n]} and {node.lineno}")
            seen[n] = node.lineno
    vs = 'error[E0277]: the trait bound `Foo: Serialize` is not satisfied\n`Foo` is not a `Serialize`'
    lf.investigate(pathlib.Path(tempfile.mkdtemp()), vs, limit=500)
    return not dup or print(dup)
results.append(("no module-level name is defined twice, and trait errors investigate without crashing", _safe(test_no_shadowed_globals)))


def test_noop_and_stub_task_guards():
    r = pathlib.Path(tempfile.mkdtemp())
    subprocess.run("git init -q && git -c user.email=t@t -c user.name=t commit -q --allow-empty -m init", shell=True, cwd=r)
    (r / ".forge").mkdir()
    (r / ".forge" / "tasks.json").write_text("{}")
    only_forge = not lf.source_changed(r)
    (r / "src").mkdir()
    (r / "src" / "server.rs").write_text('fn f() { (StatusCode::NOT_IMPLEMENTED, "") }\n')
    code = lf.source_changed(r)
    stub = lf.stub_handlers(r)
    texts = [bool(lf.STUB_TASK_RX.search(x)) for x in (
        "Replace POST /calls stub handler", "make /sms answer 201 instead of 501", "Add customer search")]
    verify = [bool(lf.VERIFY_ONLY_RX.search(x)) for x in ("Final verification: all tests pass", "Fix server.rs")]
    return only_forge and code and len(stub) == 1 and texts == [True, True, False] and verify == [True, False]
results.append(("a pass with no code change and a stub task that leaves every stub are caught", _safe(test_noop_and_stub_task_guards)))


def test_check_only_tasks():
    r = pathlib.Path(tempfile.mkdtemp())
    yes = ["Run all Rust test targets and confirm every test passes (no fake-pass)",
           "Final verification: no product code answers 501 and all tests pass",
           "Full acceptance regression: run the full test suite after CLI fix and server wiring"]
    no = ["Fix HTTP route registration", "Implement missing HTTP API routes", "Review and fix main.rs"]
    ok = all(lf.check_only(r, {"title": t}) for t in yes) and not any(lf.check_only(r, {"title": t}) for t in no)
    ok = ok and lf.check_only(r, {"title": "Final verification: no 501", "must_nostub": True})
    ok = ok and not lf.check_only(r, {"title": "Run the server", "must_serve": True})
    return ok and not lf.check_only(r, {"title": "Run the build", "build_fix": True})
results.append(("a task that only re-runs the tests closes without a worker", _safe(test_check_only_tasks)))


def test_ratchet_carries_close_code():
    r = pathlib.Path(tempfile.mkdtemp())
    subprocess.run("git init -q && git config user.email t@t && git config user.name t && mkdir -p src .forge "
                   "&& echo ok > src/a.rs && git add -A && git commit -qm init", shell=True, cwd=r)
    lf.CHECK_CMDS["fake"] = ("n=$(grep -c BAD src/a.rs); i=0; while [ $i -lt $n ]; do "
                             "echo \"src/a.rs:1:1: error[E0308]: bad\"; i=$((i+1)); done; echo 'error: could not compile'; [ $n -eq 0 ]")
    w = lambda n: (r / "src/a.rs").write_text("ok\n" + "BAD\n" * n)
    parent = {"id": "T1"}
    w(9)
    too_far = lf.save_carry(r, parent, "fake") is None
    w(2)
    carry = lf.save_carry(r, parent, "fake")
    lf.git_rollback_working_tree(r)
    clean = (r / "src/a.rs").read_text() == "ok\n"
    child = {"id": "T1.1", "carry_in": carry, "files_owned": []}
    note = lf.apply_carry(r, child, "fake")
    applied = (r / "src/a.rs").read_text().count("BAD") == 2 and "2 compile error" in note and child["carry_errors"] == 2
    owns = "src/a.rs" in child["files_owned"] and "carry_in" not in child
    same = lf.save_carry(r, child, "fake") is None  # no closer: no hand-over
    w(1)
    closer = (lf.save_carry(r, child, "fake") or {}).get("errors") == 1
    unknown = lf.compile_errors(r, "python")[0] is None
    return too_far and carry["errors"] == 2 and clean and applied and owns and same and closer and unknown
results.append(("a failed task close to building hands its code on, only when each hand-over is closer", _safe(test_ratchet_carries_close_code)))


def test_verify_faults_rust_hints_and_speed():
    r = pathlib.Path(tempfile.mkdtemp()); (r / "tests").mkdir(); (r / "tests/a.rs").write_text("")
    f = lambda vc: lf.verify_cmd_faults(vc, "rust", {"files_owned": ["tests/b.rs"]}, r)
    ok = bool(f("cargo check 2>&1 | tee /tmp/x.txt && grep -qi 'error\\[' /tmp/x.txt && { echo bad; exit 1; }"))
    ok = ok and not f("cargo check | tee /tmp/x.txt && (grep -qi 'error\\[E' /tmp/x.txt && { exit 1; } || true) && cargo test")
    ok = ok and bool(f("cargo test | grep -q 'test result:.*failures: 0'")) and bool(f("cargo test && if [ 1 ]; then echo"))
    ok = ok and bool(f("cargo test --test missing")) and not f("cargo test --test a") and not f("cargo test --test b")
    ok = ok and not f("cargo check --all-targets && cargo test --all-targets")
    hints, files = lf.rust_hints("src/c.rs:2:5: error[E0432]: unresolved import `chrono`\n"
                                 "error[E0599]: no method named `collect` found for enum `Result<MappedRows<'_, F>>`")
    ok = ok and len(hints) == 2 and "Cargo.toml" in files and "chrono" in hints[0] and lf.rust_hints("all fine")[0] == []
    lf.SPEED.update(rates=[], warned=0.0)
    fired = [bool(lf.note_speed(16000, 600, 95)) for _ in range(7)]
    fast = lf.note_speed(16000, 600, 20)
    lf.SPEED.update(rates=[], warned=0.0); lf.SPEED.pop("pending", None)
    return ok and fired == [False] * 4 + [True, False, False] and fast is None
results.append(("broken verify commands, Rust fixes by error code and a slow model are reported", _safe(test_verify_faults_rust_hints_and_speed)))


def test_blocked_task_keeps_its_carry():
    orig = lf.split_task_recursively
    lf.split_task_recursively = lambda *a, **k: [{"id": "T9.1", "depends_on": []}, {"id": "T9.2", "depends_on": []}]
    try:
        tasks = [{"id": "T9", "status": "blocked", "depth": 3, "carry_in": {"patch": "p", "errors": 1}}]
        lf.replan_blocked(pathlib.Path(tempfile.mkdtemp()), "", "", tasks)
    finally:
        lf.split_task_recursively = orig
    src = open(lf.__file__).read()
    retry_first = src.index('"carry_retry"') < src.index('task["status"] = "blocked"\n')
    return tasks[1].get("carry_in", {}).get("errors") == 1 and "carry_in" not in tasks[0] and retry_first and lf.CARRY_RETRIES >= 1
results.append(("a task that blocks close to building retries from that code, and a replan keeps it", _safe(test_blocked_task_keeps_its_carry)))


def test_worker_without_tools_is_replaced():
    orig = lf.call_llm
    answers = {"prose": {"content": "Done, the file is written."}, "tools": {"tool_calls": [{"id": "1"}]}}
    lf.call_llm = lambda url, model, *a, **k: (answers[model], "stop", {}, 0.1)
    r = pathlib.Path(tempfile.mkdtemp()); (r / ".forge").mkdir()
    try:
        swapped = lf.pick_worker(r, "u1", "prose", "tools", "u2") == ("tools", "u2")
        kept = lf.pick_worker(r, "u1", "tools", "arch", "u2") == ("tools", "u1")
        lf.call_llm = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
        unknown = lf.pick_worker(r, "u1", "prose", "tools", "u2") == ("prose", "u1")
    finally:
        lf.call_llm = orig
    return swapped and kept and unknown and "worker_no_tools" in (r / ".forge/events.jsonl").read_text()
results.append(("a worker model that never calls tools is replaced by the Architect model", _safe(test_worker_without_tools_is_replaced)))


def test_build_fix_and_struct_literal_hints():
    err = ("error[E0063]: missing field `clock` in initializer of `dealerline::server::AppState`\n"
           "  --> tests/unit_test_dealership.rs:20:5\n   |\nerror[E0063]: missing field `clock` in initializer of `AppState`\n"
           " --> tests/dealership_list.rs:23:5\n")
    hints, files = lf.rust_hints(err)
    ok = len(hints) == 1 and "AppState {" in hints[0] and "`clock`" in hints[0]
    ok = ok and {"tests/unit_test_dealership.rs", "tests/dealership_list.rs"} <= files
    src = open(lf.__file__).read()
    return ok and '[] if task.get("build_fix") else route_duty(task' in src
results.append(("a build fix skips route checks, and a new struct field points at every literal to update", _safe(test_build_fix_and_struct_literal_hints)))


def test_rust_error_count_is_complete():
    # cargo stops at the first target that fails, so without --keep-going the count depends on build order
    return "--keep-going" in lf.CHECK_CMDS["rust"]
results.append(("the Rust compile error count checks every target", _safe(test_rust_error_count_is_complete)))


def test_flaky_gate_test_reruns():
    r = pathlib.Path(tempfile.mkdtemp()); (r / ".forge").mkdir()
    flaky = {"id": "x", "gate": [("test -f once || { touch once; exit 1; }", lambda _r: True)]}
    ok1, _ = lf.run_gate(r, flaky)
    broken = {"id": "x", "gate": [("test -f never", lambda _r: True)]}
    ok2, out2 = lf.run_gate(r, broken)
    return ok1 and not ok2 and "flaky_gate" in (r / ".forge/events.jsonl").read_text()
results.append(("a gate test that fails once and passes on a rerun is flaky and does not break the build", _safe(test_flaky_gate_test_reruns)))


def test_grep_misses_named():
    r = pathlib.Path(tempfile.mkdtemp()); (r / "src").mkdir()
    (r / "src/server.rs").write_text("use std::sync::Arc;\npub struct AppState {\n    pub sim_clock: Arc<Mutex<SimClockAtomic>>,\n}\n")
    vc = ("cargo check 2>&1; test $? -eq 0 && grep -q 'sim_clock.*Arc<std::sync::Mutex<crate::clock::SimClockAtomic>>' src/server.rs "
          "&& grep -q 'use std::sync' src/server.rs && ! grep -q 'unwrap' src/server.rs")
    msg = lf.grep_misses(vc, r)
    return ("SimClockAtomic" in msg and "3:    pub sim_clock" in msg and "use std::sync" not in msg
            and "unwrap" not in msg and lf.grep_misses("cargo test", r) == "")
results.append(("a verify text check that finds nothing is named, with the closest lines", _safe(test_grep_misses_named)))


def test_reap_strays():
    r = pathlib.Path(tempfile.mkdtemp()).resolve(); (r / "target/debug").mkdir(parents=True); (r / ".forge").mkdir()
    exe = r / "target/debug/srv"; exe.write_text("#!/bin/sh\nsleep 30\n"); exe.chmod(0o755)
    other = pathlib.Path(tempfile.mkdtemp()).resolve()
    p1 = subprocess.Popen([str(exe)], cwd=r)
    p2 = subprocess.Popen(["sleep", "30"], cwd=r)          # not a build output program: kept
    p3 = subprocess.Popen([str(exe)], cwd=other)          # another project: kept
    import time as _t; _t.sleep(1.2)
    try:
        young = lf.reap_strays(r) == []                   # younger than 10 min: a live test keeps it
        killed = lf.reap_strays(r, min_age_s=0)
        _t.sleep(0.3)
        return young and killed == [p1.pid] and p1.poll() is not None and p2.poll() is None and p3.poll() is None
    finally:
        for p in (p1, p2, p3):
            p.kill()
results.append(("programs a project built and left running are stopped, others are kept", _safe(test_reap_strays)))


def test_gate_env_only_failure_makes_no_build_fix():
    r = pathlib.Path(tempfile.mkdtemp())
    subprocess.run("git init -q && git config user.email t@t && git config user.name t && mkdir .forge && echo x > ok "
                   "&& git add ok && git commit -qm init", shell=True, cwd=r)
    stack = {"id": "fake", "gate": [("test ! -f local.junk", lambda _r: True)]}
    (r / "local.junk").write_text("")   # an untracked local file breaks the gate here only
    state = {"tasks": [{"id": "T1", "status": "pending"}, {"id": "B1", "status": "blocked", "build_fix": True}]}
    lf.save_tasks(r, state)
    none = lf.ensure_green_build(r, stack, state) is None
    closed = state["tasks"][1]["status"] == "done" and not any(t["id"] == "B2" for t in state["tasks"])
    (r / "ok").unlink(); subprocess.run("git commit -qam rm", shell=True, cwd=r)
    stack2 = {"id": "fake", "gate": [("test -f ok", lambda _r: True)]}
    fix = lf.ensure_green_build(r, stack2, {"tasks": [{"id": "T1", "status": "pending"}]})
    return none and closed and fix is not None and "gate_env_only" in (r / ".forge/events.jsonl").read_text()
results.append(("a gate that fails only in the project folder makes no build fix", _safe(test_gate_env_only_failure_makes_no_build_fix)))


def test_gate_timeout_note():
    r = pathlib.Path(tempfile.mkdtemp()); (r / ".forge").mkdir()
    st = {"id": "x", "gate": [("echo \"thread 'h' panicked at tests/a.rs:65:17:\ntimeout waiting for /health response\"; false #test", lambda _r: True)]}
    ok, out = lf.run_gate(r, st)
    st2 = {"id": "x", "gate": [("echo 'assertion failed'; false #test", lambda _r: True)]}
    _, out2 = lf.run_gate(r, st2)
    return not ok and "Raise that test's waits" in out and "Raise" not in out2
results.append(("a gate test that fails on a timeout says to raise the waits", _safe(test_gate_timeout_note)))

def test_duplicate_blocked_task_is_superseded():
    assert lf.echo_captured_tests('out="$(cargo test --test t 2>&1)"; rc=$?; if [ $rc -ne 0 ]; then printf "$out"; exit 1; fi') == 'out="$(cargo test --test t 2>&1)"; rc=$?; printf \'%s\\n\' "$out"; if [ $rc -ne 0 ]; then printf "$out"; exit 1; fi'
    assert lf.echo_captured_tests("out=$(cargo test 2>&1); rc=$?; printf '%s\\n' \"$out\"; x") == "out=$(cargo test 2>&1); rc=$?; printf '%s\\n' \"$out\"; x"
    assert lf.loud_test_grep("cargo test --test t 2>&1 | grep -Eiq 'ok' || exit 1") == "set -o pipefail; cargo test --test t 2>&1 | grep -Ei 'ok' || exit 1"
    assert lf.loud_test_grep("cargo test 2>&1 | grep -q 'ok'") == "set -o pipefail; cargo test 2>&1 | grep 'ok'"
    assert lf.mktemp_tail_x('LOG=$(mktemp /tmp/verify_inbox.XXXXXX.log); cat "$LOG"') == 'LOG=$(mktemp /tmp/verify_inbox.XXXXXX); cat "$LOG"'
    assert lf.mktemp_tail_x("f=$(mktemp -t 'out.XXXX.txt')") == "f=$(mktemp -t 'out.XXXX')"
    assert lf.mktemp_tail_x("d=$(mktemp -d) && f=$(mktemp /tmp/a.XXXXXX)") == "d=$(mktemp -d) && f=$(mktemp /tmp/a.XXXXXX)"
    root = pathlib.Path(tempfile.mkdtemp())
    (root / ".forge").mkdir()
    tasks = [
        {"id": "R1", "status": "blocked", "title": "Register POST /clock/advance route", "description": ""},
        {"id": "R2", "status": "pending", "title": "Test it", "description": "", "depends_on": ["R1"]},
        {"id": "E3", "status": "pending", "title": "Register POST /clock/advance route in main.rs", "description": "", "depends_on": ["R1"]},
    ]
    out = lf.replan_blocked(root, "http://x", "m", tasks)
    assert out == ["R1"], out
    assert tasks[0]["status"] == "split" and tasks[0]["superseded_by"] == "E3"
    assert tasks[1]["depends_on"] == ["E3"], tasks[1]
    assert tasks[2]["depends_on"] == [], tasks[2]
    h, _ = lf.rust_hints("error[E0433]: failed to resolve: could not find `Server` in `axum`")
    assert h and "axum::serve" in h[0], h
    h, _ = lf.rust_hints("Path segments must not start with `:`. For capture groups, use `{capture}`.")
    assert h and "{id}" in h[0], h
    _, f = lf.rust_hints("tests/a.rs:20:5: error[E0063]: missing field `clock` in initializer of `AppState`")
    assert f == {"tests/a.rs"}, f
    t = [{"id": "A", "status": "blocked", "title": "Register POST /x route on the router"},
         {"id": "B", "status": "pending", "title": "Write integration test for POST /x"},
         {"id": "C", "status": "pending", "title": "Register POST /x route in main.rs"}]
    assert lf.duplicate_of(t[0], t)["id"] == "C"
    t5 = {"id": "T5", "status": "in_progress", "title": "Wire POST /calls route",
          "description": "Add .route(\"/calls\"). Keep POST /clock/advance working."}
    assert lf.route_duty(t5, [t5]) == ["POST /calls"]
    h = {"id": "H", "status": "in_progress", "title": "Add clock_advance handler", "description": "Handler for POST /clock/advance."}
    reg = {"id": "G", "status": "pending", "title": "Register POST /clock/advance route", "description": ""}
    assert lf.route_duty(h, [h, reg]) == [] and lf.route_duty(h, [h]) == ["POST /clock/advance"]
    r = pathlib.Path(tempfile.mkdtemp()); (r / "src").mkdir()
    (r / "src/main.rs").write_text("fn main() { dealer::server::run(); }\n")
    (r / "src/server.rs").write_text("\n" * 600 + "pub fn app() -> Router {\n    Router::new()\n        .route(\"/staff\", get(list_staff))\n        .route(\"/calls\", post(c))\n}\n")
    rb = lf.router_block(r)
    assert rb and rb[0] == "src/server.rs" and rb[1] == 600 and ".route(\"/staff\"" in rb[2], rb
    c = lf.localize_cmd("cargo check && cargo test --all-targets 2>&1 | grep -qi '^test result:' && echo OK", r)
    assert c.startswith("set -o pipefail; ") and "grep -i '^test result:'" in c, c
    c = lf.localize_cmd("cargo check && grep -q 'route.*\"/sms\"' src/main.rs && grep -q 'handle_sms' src/server.rs", r)
    assert "'route.*\"/sms\"' src/server.rs" in c and "'handle_sms' src/server.rs" in c, c
    neg = "pytest 2>&1 | tee o.txt && grep -q 'FAILED' o.txt && { echo bad; exit 1; } || true"
    assert lf.keep_exit_code(neg) == neg, lf.keep_exit_code(neg)
    assert lf.keep_exit_code("go test ./... || true") == "go test ./..."
    (r / "src/x.rs").write_text("fn a() {}\n")
    assert lf.grep_misses("cargo check > o.out; grep -qi 'error' o.out && { echo bad; exit 1; }; grep -q 'fn zed' src/x.rs", r).count("verify needs") == 1
    assert lf.grep_misses("if grep -q 'panic' src/x.rs; then exit 1; fi", r) == ""
    for e, w in [("error: comparison operators cannot be chained", "collect::<"),
                 ("error[E0599]: the method `into_iter` exists for struct `Rows<'_>`, but its trait bounds", "query_map"),
                 ("error: expected item after doc comment", "`//`")]:
        h, _ = lf.rust_hints(e)
        assert h and w in h[0], (e, h)
    big = "error: comparison operators cannot be chained\n  --> src/server.rs:40:9\n" + "warning: unused\n" * 40 + "FAIL"
    d = lf.error_digest(big)
    assert d == "error: comparison operators cannot be chained  --> src/server.rs:40:9", d
    t = [{"id": "A", "status": "blocked", "depends_on": ["P"], "title": "Register GET /inbox route"},
         {"id": "B", "status": "pending", "depends_on": ["A"], "title": "Assert ordering"},
         {"id": "C", "status": "pending", "depends_on": ["B"], "title": "Prove GET /inbox route is reachable"},
         {"id": "D", "status": "pending", "depends_on": ["A"], "title": "Next feature"}]
    lf.supersede_dependencies(t, t[0], t[2])
    assert t[1]["depends_on"] == ["P"] and t[2]["depends_on"] == ["B"] and t[3]["depends_on"] == ["C"], t
    cyc = [{"id": "X", "status": "pending", "depends_on": ["Y"]}, {"id": "Y", "status": "pending", "depends_on": ["X"]}]
    assert lf.break_dependency_cycles(cyc) == ["X->Y"] and cyc[0]["depends_on"] == [] and cyc[1]["depends_on"] == ["X"]
    xml = "<tool_call>\n<function=run_bash>\n<parameter=command>\nwc -l src/main.rs\n</parameter>\n</function>\n</tool_call><tool_call>\n<function=list_files>\n</function>\n</tool_call>"
    tc = lf.text_tool_calls(xml)
    assert [c["function"]["name"] for c in tc] == ["run_bash", "list_files"], tc
    assert _json.loads(tc[0]["function"]["arguments"]) == {"command": "wc -l src/main.rs"}, tc
    tc = lf.text_tool_calls('<tool_call>{"name": "read_file", "arguments": {"path": "a.rs"}}</tool_call>')
    assert tc and _json.loads(tc[0]["function"]["arguments"]) == {"path": "a.rs"}, tc
    assert lf.verify_timeout("cargo check && cargo test --all-targets") == 360 and lf.verify_timeout("grep -q x f") == 120
    orig = lf.compile_errors
    lf.compile_errors = lambda root, sid: (1, "src/server.rs:9:5: error[E0425]: cannot find value `x` in this scope\nwarning: unused")
    try:
        h = lf.hidden_compile_errors(r, "Compilation failed")
        assert "src/server.rs:9:5: error[E0425]" in h and "warning" not in h, h
        assert lf.hidden_compile_errors(r, "src/a.rs:1:1: error[E0308]: mismatched types") == ""
    finally:
        lf.compile_errors = orig
    return True
results.append(("a blocked task another open task duplicates is dropped; axum 0.8 hints", _safe(test_duplicate_blocked_task_is_superseded)))

for name, ok in results:
    print(("PASS " if ok else "FAIL ") + name)
print(f"{sum(o for _, o in results)}/{len(results)} passed")
raise SystemExit(0 if all(o for _, o in results) else 1)
