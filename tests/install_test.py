#!/usr/bin/env python3
"""Install, update and remove, in made-up homes. Needs the built programs:

    tests/install_test.py --bin DIR [-k WORD]

Nothing real is touched: PATH holds only stand-ins for systemctl, claude and codex plus a few
plain tools, and HOME and every XDG folder point into a temporary folder. The package is laid out
in that folder instead of /usr, and the gate it starts is the real one.
"""
import argparse, contextlib, hashlib, http.server, json, os, shutil, signal, stat, subprocess, sys, tempfile, threading, time, tomllib, traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = "sh bash fish env basename dirname head id cat bwrap ip python3 readlink mkdir sed install chmod sleep rm".split()
CHECKPOINTS = ("gate", "shell", "t3-real", "t3", "claude-mcp")

SYSTEMCTL = r'''#!/usr/bin/python3 -I
import os, shlex, signal, subprocess, sys
s = os.environ["FAKE"] + "/sd"; args = [a for a in sys.argv[1:] if a not in ("--user", "--quiet")]
os.makedirs(s, exist_ok=True); open(s + "/log", "a").write(" ".join(args) + "\n")
verb = args[0]; rt = os.environ["XDG_RUNTIME_DIR"]; home = os.environ["HOME"]; pkg = os.environ["FAKE_PKG"]
if verb in os.environ.get("FAKE_FAIL", "").split(): sys.exit("stand-in: told to fail " + verb)
own = home + "/.config/systemd/user/bloodfw-gate.service"
wants = home + "/.config/systemd/user/default.target.wants/bloodfw-gate.service"
# Like systemd: the user's own unit wins over the package's.
unit = own if os.path.exists(own) else pkg + "/usr/lib/systemd/user/bloodfw-gate.service"
def pid():
    try:
        n = int(open(s + "/pid").read())
        return n if open(f"/proc/{n}/stat").read().rsplit(")", 1)[1].split()[0] != "Z" else 0
    except (OSError, ValueError): return 0
def stop():
    if pid(): os.killpg(pid(), signal.SIGKILL)
def start():
    stop()
    line = next(l for l in open(unit) if l.startswith("ExecStart="))[10:].replace("/usr/lib/blood-box", pkg + "/usr/lib/blood-box")
    argv = shlex.split(line.replace("%h", home).replace("%t", rt))
    if not os.path.exists(argv[0]): sys.exit("stand-in: no " + argv[0])
    os.makedirs(rt + "/bloodfw", exist_ok=True)
    if os.environ.get("FAKE_GATE") == "dead": return
    p = subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL, stdout=open(s + "/gate.out", "a"), stderr=subprocess.STDOUT)
    open(s + "/pid", "w").write(str(p.pid))
if verb == "is-active": sys.exit(0 if pid() else 3)
if verb == "is-enabled": sys.exit(0 if os.path.islink(wants) else 1)
if verb == "show": print(pid() if "MainPID" in args else "no")
if verb == "enable":
    if os.path.islink(wants) and os.readlink(wants) != unit: sys.exit("stand-in: a link to another unit is already there")
    os.makedirs(os.path.dirname(wants), exist_ok=True)
    if not os.path.islink(wants): os.symlink(unit, wants)
if verb in ("start", "restart"): start()
if verb == "disable":
    if os.path.islink(wants): os.unlink(wants)
    if "--now" in args: stop()
'''

AGENT = r'''#!/usr/bin/python3 -I
import json, os, sys
name = os.path.basename(sys.argv[0]); a = sys.argv[1:]
if name == "claude" and a[:2] in (["mcp", "add"], ["mcp", "remove"]):
    if os.environ.get("FAKE_FAIL") == "mcp": sys.exit("stand-in: told to fail mcp")
    p = (os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["HOME"]) + "/.claude.json"
    d = json.load(open(p)) if os.path.exists(p) else {}
    s = d.setdefault("mcpServers", {})
    if a[1] == "add": s["blood-firewall"] = {"type": "stdio", "command": a[-1], "args": []}
    else: del s["blood-firewall"]
    json.dump(d, open(p, "w"), indent=2); sys.exit(0)
if a[:1] == ["fetch"]:
    import urllib.request
    try: print(urllib.request.build_opener(urllib.request.ProxyHandler({})).open(a[1], timeout=5).read().decode())
    except OSError as e: sys.exit(f"REAL {name} could not fetch: {e}")
print(f"REAL {name} NETNS={os.readlink('/proc/self/ns/net')}")
'''


def put(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text); path.chmod(mode)


class Env:
    def __init__(self, work, bins):
        self.dir = Path(tempfile.mkdtemp(dir=work, prefix="e"))
        self.home, self.rt, self.fake = self.dir / "home", self.dir / "r", self.dir / "f"
        self.fakebin, self.real, self.tools = self.dir / "fakebin", self.dir / "realbin", self.dir / "tools"
        for d in (self.home, self.rt, self.fake, self.fakebin, self.real, self.tools):
            d.mkdir(mode=0o700)
        put(self.fakebin / "systemctl", SYSTEMCTL, 0o755)
        for n in ("claude", "codex"):
            put(self.real / n, AGENT, 0o755)
        for n in TOOLS:
            if found := shutil.which(n, path="/usr/bin"):
                (self.tools / n).symlink_to(found)
        self.bins = bins
        self.root = self.dir / "pkg"
        self.lib, self.wrap = self.root / "usr/lib/blood-box", self.root / "usr/lib/blood-box/wrap"
        self.package()
        self.env = {"HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.rt), "FAKE": str(self.fake), "SHELL": "/usr/bin/bash",
                    "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_STATE_HOME": str(self.home / ".local/state"),
                    "PATH": f"{self.fakebin}:{self.real}:{self.tools}", "FAKE_PKG": str(self.root), "TMPDIR": str(self.dir), "LANG": "C.UTF-8"}

    def package(self):
        """Lay out the package with the script the PKGBUILD uses. Again over the top is an update, as pacman does it:
        every file is replaced by a new one, so a running program keeps the old one."""
        subprocess.run(["sh", str(ROOT / "scripts/stage.sh"), str(self.bins), str(self.root)], check=True, capture_output=True)

    def setup(self, *args, code=0, **env):
        r = subprocess.run([str(self.root / "usr/bin/bloodfw-setup"), *args], env={**self.env, **env},
                           capture_output=True, text=True, timeout=60)
        out = r.stdout + r.stderr
        assert r.returncode == code, f"bloodfw-setup {' '.join(args)} exit {r.returncode}, wanted {code}:\n{out}"
        assert "backstop" not in out, out
        return out

    def sh(self, shell, command, **env):
        r = subprocess.run([str(self.tools / shell), "-ic" if shell == "bash" else "-c", command], env={**self.env, **env},
                           stdin=subprocess.DEVNULL, start_new_session=True, capture_output=True, text=True, timeout=60)
        return r.stdout.strip()

    def calls(self):
        f = self.fake / "sd/log"
        return f.read_text().split("\n")[:-1] if f.exists() else []

    def forget_calls(self):
        put(self.fake / "sd/log", "")

    def path(self, rel):
        return self.home / rel

    def text(self, rel):
        return self.path(rel).read_text()

    def pid(self):
        """The running gate, or 0."""
        try:
            n = int((self.fake / "sd/pid").read_text())
            return n if Path(f"/proc/{n}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z" else 0
        except (OSError, ValueError):
            return 0

    def systemctl(self, *args):
        subprocess.run([str(self.fakebin / "systemctl"), "--user", *args], env=self.env, check=True, capture_output=True)

    def boxed(self, *args, command=None, **env):
        """Start claude the way a new terminal would (in HOME). An empty /etc/ssh, so this also works inside a box."""
        return subprocess.run([str(self.tools / "bwrap"), "--dev-bind", "/", "/", "--tmpfs", "/etc/ssh", "--",
                               *(command or [str(self.tools / "bash"), "-ic", " ".join(["claude", *args])])],
                              env={**self.env, **env}, cwd=self.home, stdin=subprocess.DEVNULL, start_new_session=True, capture_output=True, text=True, timeout=60)

    def snapshot(self):
        out = {}
        for d, dirs, files in os.walk(self.home):
            for n in dirs + files:
                p = Path(d) / n; s = p.lstat(); rel = str(p.relative_to(self.home))
                if rel.endswith("setup/lock"):
                    continue
                if stat.S_ISLNK(s.st_mode):
                    out[rel] = ("link", os.readlink(p))
                elif stat.S_ISREG(s.st_mode):
                    out[rel] = (stat.S_IMODE(s.st_mode), s.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        return out

    def t3(self, codex_path=None):
        d = {"theme": "dark ☂", "providerInstances": {"claudeAgent": {"driver": "claudeAgent", "config": {"homePath": "/x"}},
             "codex": {"driver": "codex", "config": {}}, "grok": {"config": {"binaryPath": "grok"}}}, "n": [1, 2.5, None, True]}
        if codex_path:
            d["providerInstances"]["codex"]["config"]["binaryPath"] = codex_path
        put(self.path(".t3/userdata/settings.json"), json.dumps(d, indent=2, ensure_ascii=False) + "\n", 0o600)
        return d

    def originals(self):
        """A lived-in home: shell file, T3 Code, Codex and Claude settings."""
        put(self.path(".bashrc"), "alias ll='ls -l'\nexport EDITOR=vi")  # no newline at the end
        self.t3()
        put(self.path(".codex/config.toml"), '# mine\nmodel = "x"\n\n[mcp_servers.other]\ncommand = "o"\n', 0o600)
        put(self.path(".claude.json"), json.dumps({"numStartups": 3, "mcpServers": {"other": {"command": "o"}}}, indent=2))
        return {r: self.text(r) for r in (".bashrc", ".t3/userdata/settings.json", ".codex/config.toml")}

    def stop(self):
        if self.pid():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.pid(), signal.SIGKILL)


@contextlib.contextmanager
def local_server():
    """A web server on this computer, for traffic that must pass the gate."""
    class Hello(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Length", "5"); self.end_headers(); self.wfile.write(b"hello")

        def log_message(self, *a):
            pass
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hello)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        yield s.server_address[1]
    finally:
        s.shutdown(); s.server_close()


def is_boxed(r, name="claude"):
    here = os.readlink("/proc/self/ns/net")
    assert r.stdout.startswith(f"REAL {name} NETNS=") and here not in r.stdout, f"not boxed: {r}"


def unboxed(e, out, name):
    assert out == f"REAL {name} NETNS={os.readlink('/proc/self/ns/net')}", f"{name} did not start normally: {out!r}"


def test_empty_home(E):
    e = E(); e.setup()
    assert e.text(".config/bloodfw/rules") == (ROOT / "rules/default.rules").read_text()
    assert "enable bloodfw-gate" in e.calls() and "start bloodfw-gate" in e.calls() and e.pid()
    assert os.readlink(f"/proc/{e.pid()}/exe") == str(e.lib / "bin/bloodfw-gate")
    assert e.sh("bash", "command -v claude") == str(e.wrap / "claude")
    is_boxed(e.boxed())


def test_nothing_that_runs_is_in_the_home(E):
    e = E(); e.originals(); e.setup("--t3", "--mcp")
    assert not e.path(".config/systemd/user/bloodfw-gate.service").exists(), "setup copied a unit"
    for d, dirs, files in os.walk(e.home):
        for n in dirs + files:
            p = Path(d) / n
            if p.is_symlink():
                assert p.resolve().is_relative_to(e.root / "usr/lib/systemd"), f"{p} -> {p.resolve()}"
            elif p.is_file():
                assert not p.stat().st_mode & 0o111 and p.read_bytes()[:4] != b"\x7fELF", f"a program in the home: {p}"
    assert str(ROOT) not in e.text(".bashrc") + e.text(".codex/config.toml") + e.text(".t3/userdata/settings.json")


def test_second_run_changes_nothing(E):
    e = E(); e.originals(); e.setup("--t3", "--mcp"); before = e.snapshot(); e.forget_calls()
    e.setup("--t3", "--mcp"); after = e.snapshot()
    assert after == before, sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    assert not [c for c in e.calls() if c.split()[0] in ("enable", "start", "restart", "daemon-reload")], e.calls()
    assert e.text(".bashrc").count("if [ -d ") == 1
    e.setup(); assert e.snapshot() == before, "a plain run after --t3 --mcp changed something"


def test_existing_rules_are_kept(E):
    e = E(); mine = "mode * strict\ndeny * a.test\n"; put(e.path(".config/bloodfw/rules"), mine, 0o600)
    e.setup(); assert e.text(".config/bloodfw/rules") == mine
    e.setup("--undo"); assert e.text(".config/bloodfw/rules") == mine


def test_refuses_and_writes_nothing(E):
    def refused(e, words, *args, code=1, **env):
        before = e.snapshot()
        out = e.setup(*args, code=code, **env)
        assert words in out, out
        assert e.snapshot() == before and not e.calls()[1:], (words, e.calls())
    refused(E(), "inside the firewall's box", BLOODFW_APP="claude")
    refused(E(), "unknown option", "--mpc", code=2)
    refused(E(), "do not go together", "--undo", "--t3", code=2)
    refused(E(), "XDG_RUNTIME_DIR", XDG_RUNTIME_DIR="")
    refused(E(), "user service manager", FAKE_FAIL="show-environment")
    refused(E(), "no T3 Code settings", "--t3")
    e = E(); put(e.path(".t3/userdata/settings.json"), "{broken"); refused(e, "not valid T3 Code settings", "--t3")
    e = E(); put(e.path(".codex/config.toml"), "= nope"); refused(e, "not valid TOML", "--mcp")
    e = E(); (e.tools / "bwrap").unlink(); refused(e, "bubblewrap is missing")
    e = E(); (e.root / "usr/lib/blood-box/bin/bloodfw-gate").unlink(); refused(e, "not complete")
    e = E(); (e.root / "usr/lib/blood-box/bin/bloodfw-box-exec").unlink(); refused(e, "not complete")
    e = E(); (e.root / "usr/lib/systemd/user/bloodfw-gate.service").unlink(); refused(e, "not complete")
    e = E()
    r = subprocess.run([str(ROOT / "app/bloodfw-setup")], env=e.env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "does not run from the source folder" in r.stdout and not e.snapshot(), r


def test_gate_that_does_not_come_up_boxes_nothing(E):
    e = E(); put(e.path(".bashrc"), "x=1\n")
    out = e.setup(code=1, FAKE_GATE="dead")
    assert "did not come up" in out and e.text(".bashrc") == "x=1\n"
    e.setup(); assert str(e.wrap) in e.text(".bashrc")


def test_each_shell(E):
    e = E(); e.setup(SHELL="/usr/bin/fish")
    wrap = str(e.wrap / "claude")
    assert e.sh("fish", "command -v claude") == wrap, e.sh("fish", "echo $PATH")
    e.setup("--undo"); assert not e.path(".config/fish/config.fish").exists()
    unboxed(e, e.sh("fish", "claude"), "claude")
    e = E(); put(e.path(".config/fish/config.fish"), "set -gx A 1\n"); e.setup("--shell", "fish"); e.setup("--undo")
    assert e.text(".config/fish/config.fish") == "set -gx A 1\n"
    e = E(); e.setup(SHELL="/usr/bin/zsh", ZDOTDIR=str(e.home / "z"))
    line = f'if [ -d "{e.wrap}" ]; then export PATH="{e.wrap}:$PATH"; fi'
    assert line in e.text("z/.zshrc") and not e.path(".bashrc").exists()
    e.setup("--undo", ZDOTDIR=str(e.home / "z")); assert not e.path("z/.zshrc").exists()
    e = E(); out = e.setup(SHELL="/bin/tcsh")
    line = f'if [ -d "{e.wrap}" ]; then export PATH="{e.wrap}:$PATH"; fi'
    assert "tcsh" in out and line in out and "NOT boxed" in out
    assert not e.path(".bashrc").exists()


def test_t3_and_mcp_change_only_their_entries(E):
    e = E(); was = e.originals()
    other = e.dir / "other"; put(other / "codex", AGENT.replace("REAL", "OTHER"), 0o755)
    d = e.t3(str(other / "codex")); e.setup("--t3", "--mcp")
    wrap = str(e.wrap)
    got = json.loads(e.text(".t3/userdata/settings.json"))
    d["providerInstances"]["claudeAgent"]["config"]["binaryPath"] = wrap + "/claude"
    d["providerInstances"]["codex"]["config"]["binaryPath"] = wrap + "/t3-codex"
    assert got == d, got
    assert stat.S_IMODE(e.path(".t3/userdata/settings.json").stat().st_mode) == 0o600
    assert e.text(".config/bloodfw/t3-codex-real") == str(other / "codex") + "\n"
    r = subprocess.run([wrap + "/t3-codex"], env={**e.env, "BLOODFW_BYPASS": "1"}, capture_output=True, text=True, timeout=20)
    assert r.stdout.startswith("OTHER "), r
    toml = tomllib.loads(e.text(".codex/config.toml"))
    mcp = str(e.root / "usr/bin/bloodfw-mcp")
    assert toml["mcp_servers"]["blood-firewall"] == {"command": mcp, "args": []}
    assert toml["model"] == "x" and toml["mcp_servers"]["other"] == {"command": "o"}
    assert e.text(".codex/config.toml").startswith(was[".codex/config.toml"])
    assert json.loads(e.text(".claude.json"))["mcpServers"]["blood-firewall"]["command"] == mcp
    assert "local claude 3773" in e.text(".config/bloodfw/rules")


def test_undo_puts_everything_back(E):
    e = E(); was = e.originals(); e.setup("--t3", "--mcp"); old_path = e.sh("bash", "echo \"$PATH\"")
    out = e.setup("--undo")
    for rel, text in was.items():
        assert e.text(rel) == text, f"{rel} is not as it was:\n{e.text(rel)!r}"
    assert set(json.loads(e.text(".claude.json"))["mcpServers"]) == {"other"}
    assert not e.pid() and not e.path(".config/systemd/user/default.target.wants/bloodfw-gate.service").is_symlink()
    assert not e.path(".config/bloodfw/t3-codex-real").exists()
    assert e.path(".config/bloodfw/rules").exists() and str(e.path(".config/bloodfw/rules")) in out and "gate.jsonl" in out
    for n in ("claude", "codex"):
        unboxed(e, e.sh("bash", n), n)
    # A terminal opened before undo still has the wrappers on PATH: it is refused, never run without the box.
    r = e.boxed(command=[str(e.tools / "bash"), "-c", "claude"], PATH=old_path)
    assert "close them and open them again" in out and r.returncode != 0 and "no socket" in r.stdout and "REAL" not in r.stdout, r
    assert "Nothing to undo" in e.setup("--undo")


def test_undo_keeps_your_edits(E):
    e = E(); e.originals(); e.setup("--t3", "--mcp")
    put(e.path(".bashrc"), e.text(".bashrc") + "alias later=1\n")
    d = json.loads(e.text(".t3/userdata/settings.json"))
    d["theme"] = "light"; d["providerInstances"]["codex"]["config"]["binaryPath"] = "/opt/mine/codex"
    put(e.path(".t3/userdata/settings.json"), json.dumps(d, indent=2) + "\n")
    # Codex rewrites its file without comments, and adds a setting.
    put(e.path(".codex/config.toml"), "\n".join(l for l in e.text(".codex/config.toml").splitlines() if not l.startswith("#")) + '\n\n[later]\nk = 1\n')
    out = e.setup("--undo")
    assert "alias later=1" in e.text(".bashrc") and "blood" not in e.text(".bashrc").lower()
    got = json.loads(e.text(".t3/userdata/settings.json"))
    assert got["theme"] == "light" and got["providerInstances"]["codex"]["config"]["binaryPath"] == "/opt/mine/codex"
    assert "binaryPath" not in got["providerInstances"]["claudeAgent"]["config"] and "you changed" in out
    toml = tomllib.loads(e.text(".codex/config.toml"))
    assert toml == {"model": "x", "mcp_servers": {"other": {"command": "o"}}, "later": {"k": 1}}, toml


def test_undo_says_what_it_could_not_do(E):
    e = E(); e.setup()
    put(e.path(".bashrc"), e.text(".bashrc") + f'PATH="{e.wrap}:$PATH"  # copy\n')
    out = e.setup("--undo", code=1); assert "NOT EVERYTHING WAS UNDONE" in out and ".bashrc line" in out, out
    e = E(); e.setup()
    out = e.setup("--undo", code=1, FAKE_FAIL="disable"); assert "was not stopped" in out and "Gate stopped" not in out, out
    e.setup("--undo"); assert not e.pid()
    e = E(); e.originals(); e.setup("--mcp")
    out = e.setup("--undo", code=1, FAKE_FAIL="mcp"); assert "claude mcp remove -s user blood-firewall" in out, out
    e.setup("--undo"); assert set(json.loads(e.text(".claude.json"))["mcpServers"]) == {"other"}
    e = E(); e.originals(); e.setup("--t3")
    put(e.path(".t3/userdata/settings.json"), e.text(".t3/userdata/settings.json") + "junk")
    out = e.setup("--undo", code=1); assert "cannot be read as settings" in out, out


def test_backups_are_never_overwritten(E):
    e = E(); was = e.originals(); e.setup("--t3", "--mcp"); e.setup("--undo"); e.setup("--t3", "--mcp")
    kept = sorted(e.path(".local/state/bloodfw/setup/backups").iterdir())
    for rel, text in was.items():
        mine = [p for p in kept if p.name.split("-", 2)[2].startswith(Path(rel).name + ".")]
        assert len(mine) >= 3, (rel, [p.name for p in kept])
        assert [p for p in mine if p.read_text() == text], f"the first copy of {rel} is gone"


def test_update_keeps_the_old_gate_until_restart(E):
    e = E()
    with local_server() as port:
        e.setup(); put(e.path(".config/bloodfw/rules"), e.text(".config/bloodfw/rules") + f"local claude {port}\n")
        mine = e.text(".config/bloodfw/rules"); old = e.pid(); url = f"http://127.0.0.1:{port}/"
        time.sleep(1.5)  # the gate reloads changed rules within a second
        e.package(); e.forget_calls()  # pacman puts new files in place
        out = e.setup()
        assert "old program" in out and "--restart" in out and "lose their connection" in out, out
        assert e.pid() == old and not [c for c in e.calls() if c.split()[0] in ("start", "restart")], e.calls()
        assert os.readlink(f"/proc/{old}/exe").endswith("(deleted)")
        # New wrappers and command line, old gate: the box and its traffic still work.
        r = e.boxed("fetch", url); assert r.stdout.startswith("hello\n"), r
        out = e.setup("--restart"); assert e.pid() != old and "Restart any running agent" in out, out
        assert os.readlink(f"/proc/{e.pid()}/exe") == str(e.lib / "bin/bloodfw-gate")
        assert "old program" not in e.setup() and e.text(".config/bloodfw/rules") == mine
        r = e.boxed("fetch", url); assert r.stdout.startswith("hello\n"), r


def test_going_back_is_installing_the_earlier_files(E):
    e = E(); e.setup()
    earlier = (e.lib / "bin/bloodfw").read_bytes(); mine = e.text(".config/bloodfw/rules")
    later = e.dir / "later"; shutil.copytree(e.bins, later)
    with (later / "bloodfw").open("ab") as f:
        f.write(b"later build")
    bins, e.bins = e.bins, later; e.package(); e.setup("--restart")
    assert (e.lib / "bin/bloodfw").read_bytes() != earlier
    e.bins = bins; e.package()  # sudo pacman -U with the earlier package file
    out = e.setup("--restart")
    assert (e.lib / "bin/bloodfw").read_bytes() == earlier and "Restart any running agent" in out
    assert e.text(".config/bloodfw/rules") == mine; is_boxed(e.boxed())


def hand_install(e, running=True):
    """What the earlier instructions built: links in ~/.local/bin, a unit, wrappers, and settings pointing at them."""
    proj = e.dir / "project/bin"; proj.mkdir(parents=True)
    e.path(".local/bin").mkdir(parents=True)
    for n in ("bloodfw", "bloodfw-gate", "bloodfw-mcp"):
        shutil.copy2(e.bins / n, proj / n); e.path(f".local/bin/{n}").symlink_to(proj / n)
    put(e.path(".local/bin/bloodfw-gui"), "#!/bin/sh\n", 0o755)
    for n in ("claude", "codex", "t3-codex"):
        put(e.path(f".local/share/bloodfw/wrap/{n}"), (ROOT / f"jail/wrap/{n}").read_text(), 0o755)
    put(e.path(".config/systemd/user/bloodfw-gate.service"),
        (ROOT / "packaging/arch/bloodfw-gate.service").read_text().replace("/usr/lib/blood-box/bin", "%h/.local/bin"))
    put(e.path(".config/bloodfw/rules"), (ROOT / "rules/default.rules").read_text())
    put(e.path(".bashrc"), 'a=1\nexport PATH="$HOME/.local/share/bloodfw/wrap:$PATH"\n')
    wrap, mcp = e.path(".local/share/bloodfw/wrap"), str(e.path(".local/bin/bloodfw-mcp"))
    d = e.t3(); d["providerInstances"]["claudeAgent"]["config"]["binaryPath"] = f"{wrap}/claude"
    d["providerInstances"]["codex"]["config"]["binaryPath"] = f"{wrap}/t3-codex"
    put(e.path(".t3/userdata/settings.json"), json.dumps(d, indent=2) + "\n")
    put(e.path(".codex/config.toml"), f'model = "x"\n\n[mcp_servers.blood-firewall]\ncommand = "{mcp}"\nargs = []\n')
    put(e.path(".claude.json"), json.dumps({"mcpServers": {"blood-firewall": {"command": mcp}}}))
    if running:
        e.systemctl("enable", "bloodfw-gate"); e.systemctl("start", "bloodfw-gate")
    e.forget_calls()
    return hand_files(e)


def hand_files(e):
    out = {}
    for rel in (".local/bin/bloodfw", ".local/bin/bloodfw-gate", ".local/bin/bloodfw-mcp", ".local/bin/bloodfw-gui",
                ".local/share/bloodfw/wrap/claude", ".local/share/bloodfw/wrap/t3-codex", ".config/systemd/user/bloodfw-gate.service"):
        p = e.path(rel)
        out[rel] = ("link", os.readlink(p)) if p.is_symlink() else ("file", p.read_bytes()) if p.exists() else None
    return out


def test_hand_install_is_moved_aside_and_keeps_running(E):
    e = E(); was = hand_install(e); old = e.pid(); wrap = e.path(".local/share/bloodfw/wrap")
    out = e.setup()
    assert "Found an earlier install made by hand" in out and "old program" in out, out
    for rel in was:
        if "wrap/" not in rel:
            assert not os.path.lexists(e.path(rel)) and str(e.path(rel)) in out, rel
    moved = list(e.path(".local/state/bloodfw/setup/moved").iterdir())
    assert len(moved) == 1 and (moved[0] / ".local/share/bloodfw/wrap/claude").is_file(), moved
    assert e.pid() == old and not [c for c in e.calls() if c.startswith(("start", "restart", "disable --now", "stop"))], e.calls()
    assert os.readlink(wrap) == str(e.wrap), "open terminals would run claude without the box"
    is_boxed(e.boxed(command=[str(wrap / "claude")]))
    got = json.loads(e.text(".t3/userdata/settings.json"))["providerInstances"]
    assert got["claudeAgent"]["config"]["binaryPath"] == f"{e.wrap}/claude"
    assert got["codex"]["config"]["binaryPath"] == f"{e.wrap}/t3-codex"
    assert e.text(".config/bloodfw/rules") == (ROOT / "rules/default.rules").read_text(), "rules changed without --t3"
    mcp = str(e.root / "usr/bin/bloodfw-mcp")
    assert tomllib.loads(e.text(".codex/config.toml"))["mcp_servers"]["blood-firewall"]["command"] == mcp
    assert json.loads(e.text(".claude.json"))["mcpServers"]["blood-firewall"]["command"] == mcp
    assert "bloodfw/wrap" not in e.text(".bashrc") and str(e.wrap) in e.text(".bashrc")
    assert "old program" in e.setup() and e.pid() == old
    e.setup("--restart")
    assert os.readlink(f"/proc/{e.pid()}/exe") == str(e.lib / "bin/bloodfw-gate")
    out = e.setup("--undo")
    assert hand_files(e) == was, (hand_files(e), was)
    assert not wrap.is_symlink() and not e.pid() and "SWITCHED OFF" in out and "enable --now bloodfw-gate" in out, out
    assert 'export PATH="$HOME/.local/share/bloodfw/wrap:$PATH"' in out and f"T3 Code program path: {wrap}/claude" in out, out
    assert not e.path(".config/systemd/user/default.target.wants/bloodfw-gate.service").is_symlink()
    assert "blood" not in e.text(".t3/userdata/settings.json") + e.text(".bashrc")
    assert json.loads(e.text(".claude.json"))["mcpServers"] == {} and tomllib.loads(e.text(".codex/config.toml")) == {"model": "x"}
    unboxed(e, e.sh("bash", "claude"), "claude")


def test_hand_install_stopped_or_occupied(E):
    e = E(); was = hand_install(e, running=False); e.setup()
    assert os.readlink(f"/proc/{e.pid()}/exe") == str(e.lib / "bin/bloodfw-gate")
    put(e.path(".local/bin/bloodfw"), "something else\n")
    out = e.setup("--undo", code=1)
    assert "something new is at" in out and e.text(".local/bin/bloodfw") == "something else\n", out
    os.unlink(e.path(".local/bin/bloodfw")); e.setup("--undo"); assert hand_files(e) == was


def test_package_removed_without_undo(E):
    for shell in ("bash", "fish"):
        e = E(); e.setup("--shell", shell)
        shutil.rmtree(e.lib)  # inside this test's own temporary folder
        unboxed(e, e.sh(shell, "claude"), "claude")
        assert str(e.wrap) not in e.sh(shell, "echo $PATH")
    e = E(); e.setup()
    # A terminal that had already run claude remembers the removed path until `hash -r`.
    r = e.sh("bash", f"claude >/dev/null 2>&1; rm -r {e.lib}; claude 2>/dev/null; echo $?; hash -r; claude").split("\n")
    assert r[0] == "127", r
    unboxed(e, r[-1], "claude")
    install = (ROOT / "packaging/arch/blood-box.install").read_text()
    assert "hash -r" in install and "T3 Code still points at the" in install and "binaryPath" in install and "BEFORE" in install


def test_interrupted_install_finishes_or_undoes(E):
    for at in CHECKPOINTS:
        e = E(); was = e.originals()
        e.setup("--t3", "--mcp", code=9, BLOODFW_SETUP_DIE_AT=at)
        e.setup("--t3", "--mcp")
        before = e.snapshot(); e.setup("--t3", "--mcp"); assert e.snapshot() == before, at
        assert e.text(".bashrc").count("if [ -d ") == 1 and e.pid(), at
        e.setup("--undo")
        for rel, text in was.items():
            assert e.text(rel) == text, (at, "finished then undone", rel, e.text(rel))
        e = E(); was = e.originals()
        e.setup("--t3", "--mcp", code=9, BLOODFW_SETUP_DIE_AT=at)
        e.setup("--undo")
        for rel, text in was.items():
            assert e.text(rel) == text, (at, "undone half way", rel, e.text(rel))
        assert set(json.loads(e.text(".claude.json"))["mcpServers"]) == {"other"}, at
        assert not e.pid(), at
        unboxed(e, e.sh("bash", "claude"), "claude")
    for at in ("moved", "gate", "t3-real", "t3", "mcp-removed"):
        e = E(); was = hand_install(e)
        e.setup(code=9, BLOODFW_SETUP_DIE_AT=at)
        e.setup()
        assert not os.path.lexists(e.path(".local/bin/bloodfw")) and e.path(".local/share/bloodfw/wrap").is_symlink(), at
        e.setup("--undo"); assert hand_files(e) == was, (at, "finished then undone")
        e = E(); was = hand_install(e)
        e.setup(code=9, BLOODFW_SETUP_DIE_AT=at)
        e.setup("--undo"); assert hand_files(e) == was and not e.pid(), (at, "undone half way")


def test_undo_cleans_up_an_older_setup(E):
    """What setup 0.7.0 left behind, including the same PATH line added twice."""
    e = E()
    old = ('\n# Blood Security Box: claude and codex run inside the Blood Firewall box (BLOODFW_BYPASS=1 to skip)\n'
           'export PATH="/usr/lib/blood-security-box/wrap:$PATH"\n')
    put(e.path(".bashrc"), "a=1\n" + old + old)
    put(e.path(".t3/userdata/settings.json"), json.dumps({"providerInstances": {
        "claudeAgent": {"config": {"binaryPath": "/usr/lib/blood-security-box/wrap/claude"}},
        "codex": {"config": {"binaryPath": "/usr/lib/blood-security-box/wrap/t3-codex"}}}}, indent=2))
    put(e.path(".codex/config.toml"), 'model = "x"\n\n[mcp_servers.blood-firewall]\ncommand = "/usr/bin/bloodfw-mcp"\nargs = []\n')
    put(e.path(".claude.json"), json.dumps({"mcpServers": {"blood-firewall": {"command": "/usr/bin/bloodfw-mcp"}}}))
    out = e.setup("--undo")
    assert "Nothing to undo" not in out, out
    assert e.text(".bashrc") == "a=1\n", e.text(".bashrc")
    assert "blood" not in e.text(".t3/userdata/settings.json")
    assert tomllib.loads(e.text(".codex/config.toml")) == {"model": "x"}
    assert json.loads(e.text(".claude.json"))["mcpServers"] == {}


def test_readme_rollback_uses_the_saved_archive(E):
    readme = (ROOT / "README.md").read_text()
    update, rollback = readme.split("### Update\n", 1)[1].split("### Rollback\n", 1)
    saved = next(line.split('cp "$previous" ')[1] for line in update.splitlines() if 'cp "$previous" ' in line)
    assert saved.startswith('"$HOME/') and saved.endswith('.pkg.tar.zst"'), saved
    assert f"sudo pacman -U {saved} &&" in rollback.split("### Remove")[0]


def test_renamed_package_shell_upgrade_and_direct_undo(E):
    old = "/usr/lib/blood-security-box/wrap"
    for upgrade in (False, True):
        e = E()
        for shell, path in (("bash", ".bashrc"), ("zsh", ".zshrc"), ("fish", ".config/fish/config.fish")):
            line = (f'if test -d "{old}"; fish_add_path --path --prepend --move "{old}"; end'
                    if shell == "fish" else f'if [ -d "{old}" ]; then export PATH="{old}:$PATH"; fi')
            line = line.replace(old, str(e.root) + old)
            put(e.path(path), "# mine\n# >>> blood-firewall >>>\n"
                "# claude and codex run inside the Blood Firewall box (BLOODFW_BYPASS=1 to skip). Remove with: bloodfw-setup --undo\n"
                + line + "\n# keep this\n# <<< blood-firewall <<<\n")
            if upgrade:
                e.setup("--shell", shell)
                assert old not in e.text(path) and str(e.wrap) in e.text(path), e.text(path)
        e.setup("--undo")
        for path in (".bashrc", ".zshrc", ".config/fish/config.fish"):
            assert e.text(path) == "# mine\n# keep this\n", e.text(path)


def test_symlinked_shell_file_stays_a_link(E):
    e = E(); put(e.path("dotfiles/bashrc"), "a=1\n"); e.path(".bashrc").symlink_to("dotfiles/bashrc")
    e.setup(); assert e.path(".bashrc").is_symlink() and str(e.wrap) in e.text("dotfiles/bashrc")
    e.setup("--undo"); assert e.path(".bashrc").is_symlink() and e.text("dotfiles/bashrc") == "a=1\n"


def test_package_holds_no_backstop_and_no_source_paths(E):
    e = E()
    files = [p for p in e.root.rglob("*") if p.is_file() and not p.is_symlink()]
    names = [str(p.relative_to(e.root)) for p in files]
    assert not [n for n in names if "backstop" in n or n.endswith("INSTALL.md") or "libwgpu" in n], names
    # Launchers written before the rename name the old folder: it must still lead to the programs and wrappers.
    old = e.root / "usr/lib/blood-security-box"
    assert os.readlink(old) == "blood-box" and (old / "wrap/claude").is_file() and (old / "bin/bloodfw").is_file()
    for n in ("bloodfw", "bloodfw-gate", "bloodfw-mcp"):
        assert os.readlink(e.root / "usr/bin" / n) == f"../lib/blood-box/bin/{n}"
    unit = (e.root / "usr/lib/systemd/user/bloodfw-gate.service").read_text()
    assert "ExecStart=/usr/lib/blood-box/bin/bloodfw-gate " in unit
    for p in files:
        if p.parent != e.lib / "bin":
            assert str(ROOT).encode() not in p.read_bytes(), p
    pkgbuild = (ROOT / "packaging/arch/PKGBUILD").read_text()
    assert "backstop" not in pkgbuild and "$top/bin/" not in pkgbuild and "install -Dm755 /usr/local" not in pkgbuild
    assert "backstop" not in (ROOT / "packaging/arch/blood-box.install").read_text()


def test_setup_private_box_guidance_and_undo_keeps_homes(E):
    e = E(); e.originals()
    out = e.setup("--t3")
    assert "bloodfw box-setup claude" in out and "bloodfw box-setup codex" in out, out
    assert "allow-project" in out and "T3 Code" in out, out
    priv = e.path(".local/share/bloodfw/homes/claude"); priv.mkdir(parents=True)
    put(priv / "note.txt", "keep-me\n")
    uout = e.setup("--undo")
    assert (priv / "note.txt").read_text() == "keep-me\n"
    assert str(e.path(".local/share/bloodfw/homes")) in uout, uout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True, type=Path)
    ap.add_argument("-k", default="")
    a = ap.parse_args()
    bins = a.bin.resolve()
    missing = [n for n in ("bloodfw", "bloodfw-gate", "bloodfw-mcp") if not (bins / n).is_file()]
    needed = [n for n in ("bwrap", "fish", "bash") if not shutil.which(n, path="/usr/bin")]
    if missing or needed:
        print(f"CANNOT RUN: missing {', '.join(missing + needed)}")
        return 2
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and a.k in n]
    if not tests:
        print("CANNOT RUN: no test matched")
        return 2
    passed = 0
    with tempfile.TemporaryDirectory(prefix="i") as work:
        for name, test in tests:
            envs = []

            def make():
                envs.append(Env(work, bins))
                return envs[-1]
            try:
                test(make)
                print(f"PASS  {name}", flush=True)
                passed += 1
            except Exception:
                print(f"FAIL  {name}\n{traceback.format_exc(limit=4)}", flush=True)
            finally:
                for e in envs:
                    e.stop()
    print(f"{passed} of {len(tests)} install checks passed, {len(tests) - passed} failed")
    return 0 if passed == len(tests) else 1


MARKER = "/run/systemd/resolve/.bloodfw-box"

if __name__ == "__main__":
    if os.path.exists(MARKER) and not os.environ.get("BSB_INSTALL_TEST_OUTSIDE"):
        # Started inside a Blood Firewall box, where setup rightly refuses. Hide the marker for this test only.
        env = {k: v for k, v in os.environ.items() if k != "BLOODFW_APP"} | {"BSB_INSTALL_TEST_OUTSIDE": "1"}
        os.execvpe("bwrap", ["bwrap", "--dev-bind", "/", "/", "--tmpfs", os.path.dirname(MARKER), "--", sys.executable, "-B", *sys.argv], env)
    sys.exit(main())
