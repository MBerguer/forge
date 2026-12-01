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

for name, ok in results:
    print(("PASS " if ok else "FAIL ") + name)
print(f"{sum(o for _, o in results)}/{len(results)} passed")
