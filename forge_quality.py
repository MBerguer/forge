#!/usr/bin/env python3
"""
forge_quality: pieces that judge the product from the outside, plus memory across runs.

- Acceptance harness: black-box tests in acceptance/, written by a separate QA role before any code exists.
  They talk to the app only through its run_cmd (HTTP on $PORT) or its CLI, so they work for every stack.
  The harness is plain Python stdlib and is written by the pipeline, never by a model.
- Acceptance runner: runs those tests and counts passed / total. A skip counts as not passed.
- Lessons: one-line, stack-wide lessons learned when a node failed and then passed. They feed later plans
  and workers, in this project and in the next ones.

No dependency on local_forge, so it can be imported from anywhere.
"""

import json
import io, tokenize
import os
import pathlib
import re
import signal
import subprocess

ACCEPT_DIR = "acceptance"
HARNESS_NAME = "_forge_harness.py"
FORGE_HOME = pathlib.Path(os.environ.get("FORGE_HOME", pathlib.Path.home() / ".local-forge"))

def listen_ports(pgid: int) -> list[int]:
    """TCP ports a process group listens on (lsof), empty when unknown. The harness carries its own copy."""
    try:
        out = subprocess.run(["lsof", "-nP", "-a", "-g", str(pgid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({int(l.rsplit(":", 1)[1]) for l in out.splitlines() if l.startswith("n") and l.rsplit(":", 1)[-1].isdigit()})



# Where each stack puts the programs it builds. run_cmd and cli_cmd name the program ("dealerline serve"),
# so these go first on PATH wherever forge or the harness runs a command: a built binary is found without install.
BIN_DIRS = ["target/debug", "target/release", "bin", "node_modules/.bin", ".venv/bin"]


def bin_env(root: pathlib.Path, env: dict | None = None) -> dict:
    env = dict(os.environ if env is None else env)
    extra = [str(pathlib.Path(root).resolve() / d) for d in BIN_DIRS]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env


HARNESS = r'''"""
Black-box acceptance harness, written by local-forge (do not edit: workers cannot own files in acceptance/).

Tests reach the app only from the outside:
  - HTTP: AppTest starts the app with run_cmd from .forge/gate.json, on a free $PORT, with its own
    DATA_DIR and DB_PATH in a temp folder, waits for the port, and stops it after the class.
  - CLI: run_cli("args") runs cli_cmd from .forge/gate.json and returns (exit code, output).

    from _forge_harness import AppTest, run_cli
    class Looks(AppTest):
        def test_create(self):
            status, body = self.app.post("/api/looks", {"type": "unas", "date": "2026-01-01"})
            self.assertEqual(status, 200)
"""
import json, os, pathlib, shlex, socket, subprocess, tempfile, time, unittest, urllib.error, urllib.request, uuid, signal

ROOT = pathlib.Path(__file__).resolve().parent.parent
# Programs the project builds (cargo, npm, venv) are found by name, the way run_cmd and cli_cmd call them.
os.environ["PATH"] = os.pathsep.join([str(ROOT / d) for d in ("target/debug", "target/release", "bin", "node_modules/.bin", ".venv/bin")] + [os.environ.get("PATH", "")])


def _gate():
    try:
        return json.loads((ROOT / ".forge" / "gate.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


import re as _re
_OWN = _re.compile(r"(?:\bexport\s+)?\b(PORT|DATA_DIR|DB_PATH)=(?:'[^']*'|\"[^\"]*\"|\S+)\s*;?\s*")  # the harness owns these
RUN_CMD = _OWN.sub("", os.environ.get("FORGE_RUN_CMD") or _gate().get("run_cmd", "")).strip()
CLI_CMD = _OWN.sub("", os.environ.get("FORGE_CLI_CMD") or _gate().get("cli_cmd", "")).strip()


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # a 3xx comes back to the test as is, so tests can check status and Location


_OPENER = urllib.request.build_opener(_NoRedirect)


def _listen_ports(pgid):
    """TCP ports the app's process group listens on (lsof), empty when unknown."""
    try:
        out = subprocess.run(["lsof", "-nP", "-a", "-g", str(pgid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({int(l.rsplit(":", 1)[1]) for l in out.splitlines() if l.startswith("n") and l.rsplit(":", 1)[-1].isdigit()})


class App:
    def __init__(self):
        self.port = _free_port()
        self.tmp = tempfile.mkdtemp(prefix="forge-accept-")
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc = None
        self.log = pathlib.Path(self.tmp) / "app.log"
        self.headers = {}  # headers of the last response, lower-case keys

    def start(self, timeout=180):
        if not RUN_CMD:
            raise RuntimeError("no run_cmd in .forge/gate.json: the app declares no way to start")
        env = {**os.environ, "PORT": str(self.port), "DATA_DIR": self.tmp, "DB_PATH": os.path.join(self.tmp, "app.db")}
        self.proc = subprocess.Popen(RUN_CMD, shell=True, cwd=str(ROOT), env=env, stdout=self.log.open("wb"),
                                     stderr=subprocess.STDOUT, start_new_session=True)
        deadline, look = time.time() + timeout, time.time() + 5
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"app exited with {self.proc.returncode} before listening:\n{self.tail()}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.5)
            if time.time() > look:
                look = time.time() + 5
                other = [p for p in _listen_ports(self.proc.pid) if p != self.port]
                if other:   # it serves, on a port of its own choosing: waiting longer changes nothing
                    self.stop()
                    raise RuntimeError(f"NOT SERVING: the app listens on port {other[0]} while $PORT={self.port}. "
                                       f"It must listen on the port in $PORT.\n{self.tail()}")
        self.stop()
        raise RuntimeError(f"app did not listen on $PORT={self.port} within {timeout}s:\n{self.tail()}")

    def tail(self, n=20):
        try:
            return "\n".join(self.log.read_text(errors="ignore").splitlines()[-n:])
        except OSError:
            return ""

    def stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                self.proc.wait(timeout=10)
            except Exception:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                except Exception:
                    pass

    def request(self, method, path, body=None, headers=None, raw=None, timeout=30):
        """Returns (status, body). body is parsed JSON when the response is JSON, else bytes."""
        data, hdrs = raw, dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                self.headers = {k.lower(): v for k, v in r.headers.items()}
                return r.status, self._parse(r.read(), r.headers.get("Content-Type", ""))
        except urllib.error.HTTPError as e:
            self.headers = {k.lower(): v for k, v in (e.headers or {}).items()}
            return e.code, self._parse(e.read(), (e.headers or {}).get("Content-Type", ""))

    @staticmethod
    def _parse(content, ctype):
        looks = (content or b"").lstrip()[:1] in (b"{", b"[")  # JSON sent without a JSON Content-Type
        if "json" in (ctype or "") or looks:
            try:
                return json.loads(content or b"null")
            except ValueError:
                return content
        return content

    def run_cmd(self, args="", **kw):  # tests sometimes call the CLI through the app object
        return run_cli(args, **kw)

    run_cli = run_cmd

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body, **kw)

    def put(self, path, body=None, **kw):
        return self.request("PUT", path, body, **kw)

    def patch(self, path, body=None, **kw):
        return self.request("PATCH", path, body, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)

    def upload(self, path, field, filename, content, content_type="application/octet-stream", fields=None):
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (fields or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
                     f"Content-Type: {content_type}\r\n\r\n".encode() + content + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        return self.request("POST", path, raw=b"".join(parts),
                            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})


class _ClassApp:
    """self.app / cls.app: the class's running app, started on first use. A test class that overrides setUpClass
    or setUp and forgets super() still gets its app, and it stops when the class is done."""

    def __get__(self, obj, owner):
        app = owner.__dict__.get("_forge_app")
        if app is None:
            app = App()
            type.__setattr__(owner, "_forge_app", app)
            owner.addClassCleanup(app.stop)
            app.start()
        return app


class AppTest(unittest.TestCase):
    """One running app per test class. Never skip: if the app cannot start, every test fails."""
    app = _ClassApp()

    @classmethod
    def setUpClass(cls):
        cls.app  # start it now, so a broken app fails here with its own message




try:
    _PROG = os.path.basename(shlex.split(CLI_CMD)[-1]) if CLI_CMD else ""
except ValueError:
    _PROG = ""


_CLI_DIRS = {}


def _cli_data_dir():
    """One data dir per test, so `add` then `list` in the same test share a database and tests stay isolated."""
    import inspect
    key = "module"
    for fr in inspect.stack()[2:]:
        obj = fr.frame.f_locals.get("self") or fr.frame.f_locals.get("cls")
        if isinstance(obj, unittest.TestCase):
            key = obj.id()
            break
        if isinstance(obj, type) and issubclass(obj, unittest.TestCase):
            key = obj.__name__
            break
    if key not in _CLI_DIRS:
        _CLI_DIRS[key] = tempfile.mkdtemp(prefix="forge-cli-")
    return _CLI_DIRS[key]


# Tests often pass --data-dir self.data_dir. Every test case gets the same per-test dir run_cli uses.
# A test may also set its own: self.data_dir = "/tmp/x" (then that one is used).
unittest.TestCase.data_dir = property(lambda self: self.__dict__.get("_forge_data_dir") or _cli_data_dir(),
                                      lambda self, v: self.__dict__.__setitem__("_forge_data_dir", v))


_CARGO_DIAG = _re.compile(r"^(warning|error)(\[\w+\])?: ")
_CARGO_MORE = _re.compile(r"^\s*(-->|\||=|\d+\s*\||\.\.\.)|^\s*$")
_CARGO_STEP = _re.compile(r"^\s*(Compiling|Finished|Running|Blocking|Building|Checking|Fresh) |^warning: `[^`]+` \(.*\) generated ")


def _quiet(err):
    """Drop the build tool's own chatter (cargo warnings and steps) from stderr: tests read what the program said."""
    keep, skipping = [], False
    for l in (err or "").splitlines():
        if _CARGO_STEP.match(l):
            continue
        if _CARGO_DIAG.match(l) and not l.startswith("error: "):
            skipping = True
            continue
        if skipping and _CARGO_MORE.match(l):
            continue
        skipping = False
        keep.append(l)
    return "\n".join(keep) + ("\n" if keep else "")


def run_cli(args="", input_text=None, timeout=60, data_dir=None, env=None, **_ignored):
    if not CLI_CMD:
        raise RuntimeError("no cli_cmd in .forge/gate.json")
    if isinstance(args, (list, tuple)):   # run_cli(["lead", "add", "--name", "Ann Lee"]) quotes each item
        args = " ".join(shlex.quote(str(a)) for a in args)
    args = (args or "").strip()
    if _PROG and (args == _PROG or args.startswith(_PROG + " ")):
        args = args[len(_PROG):].lstrip()  # tests often repeat the program name: run_cli("app add x")
    tmp = str(data_dir) if data_dir else _cli_data_dir()
    env = {**os.environ, "DATA_DIR": tmp, "DB_PATH": os.path.join(tmp, "app.db"), **(env or {})}
    p = subprocess.run(f"{CLI_CMD} {args}", shell=True, cwd=str(ROOT), env=env, input=input_text,
                       capture_output=True, text=True, timeout=timeout)
    _trace(args, p.returncode, p.stderr or "", p.stdout or "")
    return p.returncode, (p.stdout or "") + _quiet(p.stderr)


def _trace(args, rc, err, out):
    """forge reads what the program said to each failing call: a test that only checks the exit code hides it."""
    path = os.environ.get("FORGE_CLI_TRACE")
    if not path or rc == 0:
        return
    keep = [l for l in (err + "\n" + out).splitlines()
            if l.strip() and not _re.match(r"\s*(warning|-->|\||=|\d+ \||Compiling|Finished|Running|Blocking)", l)]
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"args": args[:200], "rc": rc, "said": "\n".join(keep)[:400]}) + "\n")
    except OSError:
        pass
'''


def install_harness(root: pathlib.Path) -> pathlib.Path:
    d = root / ACCEPT_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = d / HARNESS_NAME
    p.write_text(HARNESS, encoding="utf-8")
    return p


def acceptance_files(root: pathlib.Path) -> list[pathlib.Path]:
    d = root / ACCEPT_DIR
    return sorted(d.glob("test_*.py")) if d.is_dir() else []


def parse_unittest(out: str) -> dict:
    m = re.search(r"Ran (\d+) tests?", out)
    total = int(m.group(1)) if m else 0
    bad = 0
    m2 = re.search(r"FAILED \(([^)]*)\)", out)
    if m2:
        for k, v in re.findall(r"(failures|errors|skipped|unexpected successes)=(\d+)", m2.group(1)):
            bad += int(v)
    else:
        m3 = re.search(r"OK \(skipped=(\d+)", out)
        if m3:
            bad += int(m3.group(1))  # a skipped acceptance test did not prove anything
    if total == 0 and re.search(r"Error|Traceback", out):
        return {"total": 0, "passed": 0, "import_error": True}
    return {"total": total, "passed": max(0, total - bad), "import_error": False}


BASELINE = ".forge/acceptance_baseline.json"


def test_names(text: str) -> set[str]:
    return set(re.findall(r"^\s*def (test_\w+)", text, re.M))


def assert_count(text: str) -> int:
    return len(re.findall(r"\bself\.assert\w*\(|^\s*assert\b|\bself\.fail\(", text, re.M))


def save_baseline(root: pathlib.Path) -> int:
    """Record the acceptance suite forge wrote. Only forge's QA steps call this; nothing else may change the suite."""
    files = {str(f.relative_to(root)): f.read_text(encoding="utf-8") for f in acceptance_files(root)}
    p = root / BASELINE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(files, ensure_ascii=False, indent=1), encoding="utf-8")
    return sum(len(test_names(t)) for t in files.values())


def load_baseline(root: pathlib.Path) -> dict:
    try:
        return json.loads((root / BASELINE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def weakens(old: str, new: str) -> str | None:
    """Why a revised test file is weaker than the old one, or None. A revision may fix a test; it may never drop one."""
    gone = sorted(test_names(old) - test_names(new))
    if gone:
        return f"removes tests: {', '.join(gone)}"
    if assert_count(new) < assert_count(old):
        return f"has fewer assertions ({assert_count(new)} < {assert_count(old)})"
    return None


def guard_acceptance(root: pathlib.Path) -> list[str]:
    """Put back any acceptance file that lost tests or assertions, and remove test files forge did not write.
    The suite is the measure of done, so nobody but forge's QA step may shrink it."""
    base = load_baseline(root)
    if not base:
        return []
    fixed = []
    for rel, text in base.items():
        p = root / rel
        cur = p.read_text(encoding="utf-8") if p.exists() else ""
        if not cur or weakens(text, cur):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            fixed.append(rel)
    for f in acceptance_files(root):
        rel = str(f.relative_to(root))
        if rel not in base:
            f.unlink()
            fixed.append(rel)
    return fixed


def run_acceptance(root: pathlib.Path, timeout: int = 1200) -> dict:
    """Run every acceptance test. ok is False when any test fails, errors, skips, or does not load."""
    restored = guard_acceptance(root)
    files = acceptance_files(root)
    if not files:
        return {"ok": True, "present": False, "passed": 0, "total": 0, "out": ""}
    install_harness(root)  # forge owns the harness: every run gets the current version
    cmd = ["python3", "-m", "unittest", "discover", "-s", ACCEPT_DIR, "-p", "test_*.py", "-t", ACCEPT_DIR]
    trace = root / ".forge" / "cli_trace.jsonl"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_text("", encoding="utf-8")
    p = subprocess.Popen(cmd, cwd=str(root), env={**bin_env(root), "FORGE_CLI_TRACE": str(trace)}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        out = (p.communicate()[0] or "") + f"\nTIMEOUT: acceptance exceeded {timeout}s"
    r = parse_unittest(out or "")
    declared = sum(len(re.findall(r"^\s*def test_", f.read_text(encoding="utf-8", errors="ignore"), re.M)) for f in files)
    if declared > r["total"]:  # tests that never ran (app did not start, import error) count as failed
        r["total"] = declared
    ok = p.returncode == 0 and r["total"] > 0 and r["passed"] == r["total"]
    said = cli_errors(trace)
    why = failure_groups(out or "")
    out = (out or "")[-20000:] + (("\n\nWHY THE TESTS FAIL (most common first):\n" + why) if why else "") + (("\n\nWHAT THE PROGRAM SAID TO THE FAILING CLI CALLS (most common first):\n" + said) if said else "")
    return {"ok": ok, "present": True, "passed": r["passed"], "total": r["total"], "restored": restored,
            "import_error": r["import_error"], "out": out}


def quote_split_values(root: pathlib.Path, trace: pathlib.Path) -> list[str]:
    """A test wrote run_cli("x add --name Acme Motors"): the shell splits the value and the program rejects
    'Motors'. When the trace shows that exact rejection, quote the value in the test. Returns the fixed calls."""
    if not trace.exists():
        return []
    bad = set()
    for line in trace.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            said = json.loads(line).get("said", "")
        except ValueError:
            continue
        bad |= {w for w in re.findall(r"unexpected argument '([^'-][^']*)'|unrecognized arguments?: ([^-\s]\S*)", said)
                for w in w if w}
    if not bad:
        return []
    fixed = []
    value = re.compile(r"(--[\w-]+) ([^\s'\"{}-][^\s'\"{}]*(?: [^\s'\"{}-][^\s'\"{}]*)+)(?= --|\s*[\"']?$)")
    for f in acceptance_files(root):
        text = f.read_text(encoding="utf-8")

        def fix_value(v, q):
            if not set(v.group(2).split()) & bad:
                return v.group(0)
            fixed.append(f"{f.name}: {v.group(1)} {v.group(2)}")
            return f"{v.group(1)} {q}{v.group(2)}{q}"
        # Python's tokenizer finds every string literal: calls are often built from several literals and comments
        # hold apostrophes, so a regex over the source pairs the wrong quotes
        edits = []
        try:
            lines = text.splitlines(keepends=True)
            offs = [0]
            for l in lines:
                offs.append(offs[-1] + len(l))
            pos = lambda rc: offs[rc[0] - 1] + rc[1]
            fstarts = []  # Python 3.12+ splits an f-string into FSTRING_START, MIDDLE and END tokens (PEP 701)
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == getattr(tokenize, "FSTRING_START", -1):
                    fstarts.append(pos(tok.start))
                    continue
                if tok.type == getattr(tokenize, "FSTRING_END", -1) and fstarts:
                    start = fstarts.pop()
                    if fstarts:  # a nested f-string is handled with the outer one
                        continue
                    lit = text[start:pos(tok.end)]
                elif tok.type == tokenize.STRING and not fstarts:
                    start, lit = pos(tok.start), tok.string
                else:
                    continue
                if " --" not in " " + lit or lit.lstrip("rRbBuUfF")[:3] in ('"""', "'''"):
                    continue
                q = "'" if lit.endswith('"') else '"'
                new = value.sub(lambda v: fix_value(v, q), lit)
                if new != lit:
                    edits.append((start, start + len(lit), new))
        except (tokenize.TokenError, SyntaxError, IndentationError):
            continue
        if edits:
            for a, b, new in reversed(edits):
                text = text[:a] + new + text[b:]
            f.write_text(text, encoding="utf-8")
    if fixed:
        save_baseline(root)
    return fixed


FAIL_LINE = re.compile(r"^(AssertionError|[A-Z]\w*(Error|Exception))\b.*$", re.M)
HARNESS_MISUSE = re.compile(r"unexpected keyword argument|object has no attribute|takes \d+ positional argument|missing \d+ required positional")


def failure_groups(out: str, limit: int = 10) -> str:
    """The last error line of every failing test, grouped: one product gap often explains many failures."""
    count: dict[str, list] = {}
    for m in FAIL_LINE.finditer(out):
        line = m.group(0).strip()
        key = re.sub(r"\d{4,}", "N", re.sub(r"'[^']*'", "'X'", line))[:160]
        count.setdefault(key, [0, line])[0] += 1
    rows = sorted(count.values(), key=lambda v: -v[0])[:limit]
    tag = lambda l: " [the test misuses the harness API: fix the test]" if HARNESS_MISUSE.search(l) else ""
    return "\n".join(f"{n} test(s): {line[:200]}{tag(line)}" for n, line in rows)


def cli_errors(trace: pathlib.Path, limit: int = 8) -> str:
    """The distinct first error lines of the failing CLI calls, with how many calls hit each."""
    if not trace.exists():
        return ""
    count: dict[str, list] = {}
    for line in trace.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        first = next((l.strip() for l in rec.get("said", "").splitlines() if l.strip()), f"exit {rec.get('rc')} with no output")
        key = re.sub(r"\d+", "N", first)[:200]
        count.setdefault(key, [0, first, rec.get("args", "")])[0] += 1
    rows = sorted(count.values(), key=lambda v: -v[0])[:limit]
    return "\n".join(f"{n} call(s): {first}   (e.g. args: {args[:240]})" for n, first, args in rows)


# =========================
# LESSONS (memory across runs, per stack)
# =========================
MAX_LESSONS = 40


def lessons_path(stack_id: str) -> pathlib.Path:
    home = pathlib.Path(os.environ.get("FORGE_HOME", pathlib.Path.home() / ".local-forge"))
    return home / "lessons" / f"{stack_id}.md"


def load_lessons(stack_id: str, n: int = 12) -> list[str]:
    p = lessons_path(stack_id)
    if not p.exists():
        return []
    items = [l[2:].strip() for l in p.read_text(encoding="utf-8").splitlines() if l.startswith("- ")]
    return items[-n:]


def add_lesson(stack_id: str, text: str) -> bool:
    text = " ".join((text or "").split())[:300]
    if len(text) < 15:
        return False
    p = lessons_path(stack_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    items = [l[2:].strip() for l in p.read_text(encoding="utf-8").splitlines() if l.startswith("- ")] if p.exists() else []
    norm = lambda s: re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    if any(norm(text) == norm(i) for i in items):
        return False
    items = (items + [text])[-MAX_LESSONS:]
    p.write_text(f"# Lessons for {stack_id}\n\n" + "\n".join(f"- {i}" for i in items) + "\n", encoding="utf-8")
    return True


def lessons_block(stack_id: str) -> str:
    items = load_lessons(stack_id)
    return ("Lessons from earlier runs on this stack (follow them):\n" + "\n".join(f"- {i}" for i in items)) if items else ""
