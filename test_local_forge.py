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

for name, ok in results:
    print(("PASS " if ok else "FAIL ") + name)
print(f"{sum(o for _, o in results)}/{len(results)} passed")
