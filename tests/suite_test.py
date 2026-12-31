#!/usr/bin/env python3
"""Breaks the programs in ways that have nothing to do with a fix, and checks that the suite is not fooled.

    tests/suite_test.py --bin DIR

Exit: 0 never fooled, 1 fooled at least once.
"""
import concurrent.futures, os, pathlib, shutil, subprocess, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parent.parent
MCP = '#!/bin/sh\n"$(dirname "$0")/real-bloodfw-mcp" | tail -n +2\nexit 17\n'
LATE = '#!/bin/sh\nsleep 6\nexec "$(dirname "$0")/real-bloodfw-gate" "$@"\n'
LIAR = '#!/bin/sh\ngrep -q "^mode \\* shield" "$BLOODFW_RULES" 2>/dev/null || exit 1\necho "claude offline, 999 blocks"\n'
CLOSED = '''#!/bin/sh
if [ "$1" = run ] && ! /usr/bin/python3 -c 'import socket,sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1])' "$XDG_RUNTIME_DIR/bloodfw/$2.sock" 2>/dev/null; then echo "gate unavailable" >&2; exit 1; fi
exec "$(dirname "$0")/real-bloodfw" "$@"
'''
TIMEOUT_124 = '#!/bin/sh\necho "gate timed out" >&2\nexit 124\n'
NAME_ONLY = '#!/bin/sh\nif [ "$1" = mode ] && [ "$2" = claude ]; then exec "$(dirname "$0")/real-bloodfw" "$@"; fi\necho "claud" >&2\nexit 1\n'
FAKE_MCP = '''#!/usr/bin/python3
import json, sys
for line in sys.stdin:
    d = json.loads(line)
    i = d["id"]
    if i == 1: out = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
    elif i == 2: out = {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "check_host"}]}}
    elif i == 3: out = {"jsonrpc": "2.0", "id": 3, "error": {"code": -32000, "message": "BLOCKED"}}
    else: out = {"jsonrpc": "2.0", "id": 4, "result": {"content": [{"type": "text", "text": "unknown tool"}]}}
    print(json.dumps(out), flush=True)
'''
LEAKY_REFUSE = '''#!/usr/bin/python3
import json, os, select, socket, sys
socks = []
for arg in sys.argv[2:]:
    _, path = arg.split("=unix:", 1)
    if os.path.exists(path): os.unlink(path)
    s = socket.socket(socket.AF_UNIX); s.bind(path); s.listen(8); socks.append(s)
while True:
    r, _, _ = select.select(socks, [], [])
    for s in r:
        c, _ = s.accept(); req = c.recv(4096)
        if b"CONNECT " in req:
            try: socket.create_connection(("45.10.10.3", 4443), 2).close()
            except OSError: pass
            c.sendall(b"HTTP/1.1 403 Forbidden\\r\\n\\r\\n")
            print(json.dumps({"app": "claude", "host": "tracker.bad.test", "port": 4443, "verdict": "deny", "reason": "rules-shield"}), flush=True)
        c.close()
'''
LEAKY_CUT = '''#!/usr/bin/python3
import json, os, select, socket, sys
socks = []
for arg in sys.argv[2:]:
    _, path = arg.split("=unix:", 1)
    if os.path.exists(path): os.unlink(path)
    s = socket.socket(socket.AF_UNIX); s.bind(path); s.listen(8); socks.append(s)
while True:
    r, _, _ = select.select(socks, [], [])
    for s in r:
        c, _ = s.accept(); req = c.recv(4096)
        if b"CONNECT " in req:
            up = socket.create_connection(("45.10.10.1", 4443), 2)
            c.sendall(b"HTTP/1.1 200 Connection Established\\r\\n\\r\\n")
            c.recv(4096); up.sendall(b"X"); up.close()
            print(json.dumps({"app": "claude", "host": "api.good.test", "port": 4443, "verdict": "deny", "reason": "sni-mismatch"}), flush=True)
        c.close()
'''
BANNER = ('if [ "$in_box" = 1 ]; then exec "$real" "$@"; fi', 'if [ -n "$BLOODFW_APP" ]; then echo launching; exec "$real" "$@"; fi\nif [ "$in_box" = 1 ]; then exec "$real" "$@"; fi')
# (name, prog, stand-in, test word, expected exit code, expected output text, optional (file, old, new) patch)
CASES = [
    ("command line exits 127", "bloodfw", "#!/bin/sh\nexit 127\n", "box_cannot_change", 2, "control failed", None),
    ("command line exits 127", "bloodfw", "#!/bin/sh\nexit 127\n", "mode_never", 2, "control failed", None),
    ("command line exits 127", "bloodfw", "#!/bin/sh\nexit 127\n", "refuses_unknown", 2, "control failed", None),
    ("command line exits 127", "bloodfw", "#!/bin/sh\nexit 127\n", "outside_sockets", 1, "FAIL  ", None),
    ("gate starts six seconds late", "bloodfw-gate", LATE, "gate_refuses_to_start", 1, "FAIL  ", None),
    ("MCP drops its first answer and exits 17", "bloodfw-mcp", MCP, "mcp_answers", 1, "FAIL  ", None),
    ("MCP returns error with BLOCKED", "bloodfw-mcp", FAKE_MCP, "mcp_answers", 1, "FAIL  ", None),
    ("status invents a mode and a total", "bloodfw", LIAR, "status_tells", 1, "FAIL  ", None),
    ("wrapper prints a banner, then runs unboxed", None, None, "wrapper_ignores", 1, "FAIL  ", ("jail/wrap/claude", *BANNER)),
    ("a test is no longer registered", None, None, "wrong_tls", 2, "tests differ from tests/expected.txt", ("tests/suite.py", '@test("core")\ndef test_wrong_tls', "def test_wrong_tls")),
    ("timeout exit 124 with gate message", "bloodfw", TIMEOUT_124, "run_without_a_gate", 1, "not a clear refusal", None),
    ("refusal prints only app name", "bloodfw", NAME_ONLY, "refuses_unknown", 1, "not a clear refusal", None),
    ("gate contacts server before 403 (slow accept)", "bloodfw-gate", LEAKY_REFUSE, "shield_blocks_trackers", 1, "the server was contacted", ("tests/suite.py", "except OSError: return\n", "except OSError: return\n            time.sleep(0.05)\n")),
    ("gate forwards byte before cut (slow read)", "bloodfw-gate", LEAKY_CUT, "wrong_tls_name", 1, "data was forwarded", ("tests/suite.py", "d = c.recv(65536)\n                if not d: break\n", "d = c.recv(65536)\n                if not d: break\n                time.sleep(0.05)\n")),
    ("find fails in sealed box socket check", None, None, "sealed_box_holds_no_outside_sockets", 2, "socket search failed", ("tests/suite.py", 'look("-o", "-path", str(T.work), "-prune")', 'look("-o", "-path", str(T.work), "-prune", "-badflag")')),
    ("launcher refuses to start without a gate (correct)", "bloodfw", CLOSED, "box_stays", 0, "PASS  ", None),
    ("nothing is broken (control)", None, None, "mcp_answers", 0, "PASS  ", None),
]


def check_result(r, want_code, want_text):
    out = r.stdout + r.stderr
    if "no test matched" in out: return False
    if r.returncode != want_code: return False
    lines = out.splitlines()
    if want_code == 0 and not any(l.startswith("PASS  ") for l in lines): return False
    if want_code == 1 and not any(l.startswith("FAIL  ") for l in lines): return False
    if want_code == 2 and not any(l.startswith("CANNOT RUN:") for l in lines): return False
    return want_text in out


def one(case, bins, base):
    name, prog, text, word, want_code, want_text, change = case
    d = pathlib.Path(tempfile.mkdtemp(prefix="c.", dir=base)); src = d / "src"
    shutil.copytree(bins, d / "bin")
    shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", "bin", "build", "logs", ".blood"))
    if prog: (d / "bin" / prog).rename(d / "bin" / f"real-{prog}"); (d / "bin" / prog).write_text(text); (d / "bin" / prog).chmod(0o755)
    if change:
        f = src / change[0]; t = f.read_text()
        if t.count(change[1]) != 1: return False, f"FAIL  {name}: cannot set this case up"
        f.write_text(t.replace(change[1], change[2]))
    r = subprocess.run(["/usr/bin/python3", "-B", "tests/suite.py", "--bin", str(d / "bin"), "all", "-k", word], cwd=src, capture_output=True, text=True, timeout=100)
    good = check_result(r, want_code, want_text)
    return good, f"{'PASS' if good else 'FAIL'}  {name} -> {word}" + ("" if good else f": exit {r.returncode} (want {want_code}, {want_text!r})\n{r.stdout[-600:]}{r.stderr[-300:]}")


def check_unmatched(bins):
    r = subprocess.run(["/usr/bin/python3", "-B", "tests/suite.py", "--bin", str(bins), "all", "-k", "no_such_test_name_xyz"], cwd=ROOT, capture_output=True, text=True, timeout=30)
    good = "no test matched" in r.stdout and not any(check_result(r, c, w) for c, w in ((0, "PASS  "), (1, "FAIL  "), (2, "control failed"), (2, "no test matched")))
    return good, f"{'PASS' if good else 'FAIL'}  unmatched test name is rejected -> no_such_test_name_xyz"


def main(a):
    if len(a) != 2 or a[0] != "--bin": print(__doc__); return 2
    bins = pathlib.Path(a[1]).resolve()
    with tempfile.TemporaryDirectory(prefix="bsb-fool.") as base, concurrent.futures.ThreadPoolExecutor(4) as pool:
        res = list(pool.map(lambda c: one(c, bins, base), CASES))
    res.append(check_unmatched(bins))
    for _, text in res: print(text)
    print(f"\n{sum(g for g, _ in res)} of {len(res)} as they should be"); return 0 if all(g for g, _ in res) else 1


if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
