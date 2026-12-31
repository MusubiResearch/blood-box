#!/usr/bin/env python3
"""End-to-end tests for BloodBox, in a sealed box.

    tests/suite.py --bin DIR [core|gaps|all] [-k WORD] [--jobs N]

Each test gets its own two network namespaces: "this computer", where the gate and the test run, and, on the far
end of a veth pair, the made-up internet and the other devices. It also gets its own runtime folder and a
read-only view of the disk. It cannot reach the real internet, a running firewall, or your settings, and
tests never collide, so several run at once. core = must always pass. gaps = known problems; each fails until its roadmap step is done.
A refusal only counts when the same server was reachable a moment before and the gate logged the right reason.
Exit: 0 all passed, 1 a test failed, 2 a test could not run properly (never counted as a pass or a catch).
"""
import concurrent.futures, ctypes, itertools, fcntl, ipaddress, json, os, pathlib, pty, re, select, shutil, socket, struct, subprocess, sys, tempfile, termios, threading, time, traceback

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = "/usr/bin/python3"
# Public-looking addresses that exist only inside this run's network namespace.
HOSTS = {"api.good.test": "45.10.10.1", "web.good.test": "45.10.10.2", "tracker.bad.test": "45.10.10.3",
         "sneaky.good.test": "10.9.9.9", "tailnet.good.test": "100.64.0.9",
         "pub6.good.test": "2606:4700::1", "priv6.good.test": "fd00::1",
         "loopalias.good.test": "127.0.0.1"}
EXTRA_V4 = ["100.63.255.254", "100.128.0.1", "169.254.1.9", "172.16.0.9", "172.15.255.254", "172.32.0.1",
            "192.168.1.9", "192.167.255.254", "192.169.0.1", "45.10.10.99", "100.64.0.10",
            "4000::1", "2001:db8::1", "198.18.0.1"]
EXTRA_HOSTS = [
    ("10.9.9.9", "mix-priv-first.good.test"), ("45.10.10.1", "mix-priv-first.good.test"),
    ("45.10.10.1", "mix-pub-first.good.test"), ("10.9.9.9", "mix-pub-first.good.test"),
    ("45.10.10.99", "mix-pub-down.good.test"), ("10.9.9.9", "mix-pub-down.good.test"),
    ("100.64.0.9", "devbox.tail-test.ts.net"), ("100.64.0.9", "devbox"),
    ("100.64.0.10", "otherbox.tail-test.ts.net"), ("100.64.0.10", "otherbox"),
    ("100.64.0.10", "moved.tail-test.ts.net"),
    ("45.10.10.1", "moved-pub.tail-test.ts.net"),
    ("100.64.0.10", "multi.tail-test.ts.net"), ("100.64.0.9", "multi.tail-test.ts.net"),
    ("45.10.10.1", "gitpub.good.test"), ("100.64.0.9", "gitpriv.good.test"),
    ("4000::1", "reserved6.good.test"), ("2001:db8::1", "doc6.good.test"), ("198.18.0.1", "bench4.good.test"),
]
# Addresses of "this computer" in the tests. Everything in HOSTS and EXTRA_V4 (except loopback) is another machine.
OWN_HOSTS = {"self.tail-test.ts.net": "100.64.0.1", "self6.good.test": "fd7a:115c:a1e0::1", "selfpub.good.test": "45.10.10.200"}
OWN = list(OWN_HOSTS.values())
# The two ends of the cable between this computer and the others.
LINK, LINK6 = ("10.255.0.1", "10.255.0.2"), ("fd99::1", "fd99::2")
PEER_FD = 9
# Tests that mostly wait: their time limit in seconds (the others have 120).
LONG = {"test_quiet_tunnel_outlives_a_stalled_request": 180}
RULES = """mode * shield
mode codex strict
allow codex api.good.test
deny * tracker.bad.test
local claude 3773
"""


class Broken(Exception):
    """The test itself could not run. Says nothing about the firewall."""


def outer(bins, which, word, jobs):
    if not shutil.which("bwrap") or not shutil.which("ip"):
        print("CANNOT RUN: needs bwrap and ip"); return 2
    have = sorted(f"{kind} {f.__name__}" for kind, _, f in TESTS)
    want = (ROOT / "tests/expected.txt").read_text().split("\n")[:-1]
    loose = [n for n, v in globals().items() if n.startswith("test_") and v not in [t[2] for t in TESTS]]
    if have != want or loose:
        print(f"CANNOT RUN: tests differ from tests/expected.txt: {sorted(set(have) ^ set(want)) + loose}"); return 2
    names = [f.__name__ for kind, _, f in TESTS if which in ("all", kind) and word in f.__name__]
    if not names: print("CANNOT RUN: no test matched"); return 2
    # A test that mostly waits gets its own thread, so it does not take one of the `jobs` places.
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool, concurrent.futures.ThreadPoolExecutor(len(LONG)) as beside:
        codes = []
        failures = []
        run = lambda n: sealed(["--bin", bins, "all", "--only", n])
        # Complete the paired clone comparison before competing transfers start.
        timed = "test_github_login_door"
        first = [run(timed)] if timed in names else []
        rest = [n for n in names if n != timed]
        waiting = [beside.submit(run, n) if n in LONG else None for n in rest]
        waiting = [w or pool.submit(run, n) for n, w in zip(rest, waiting)]
        for code, text in itertools.chain(first, (w.result() for w in waiting)):
            # A pass needs both a zero exit and a PASS line, so a test that never ran cannot count.
            ok = code == 0 and text.startswith("PASS  ")
            codes.append(0 if ok else 1 if code == 1 and text.startswith("FAIL  ") else 2)
            report = text.rstrip() or "CANNOT RUN: a test printed nothing"
            if not ok: failures.append(report)
            print(report, flush=True)
            if os.environ.get("BSB_SUITE_LOG"):
                with open(os.environ["BSB_SUITE_LOG"], "a") as log:
                    print(report, file=log)
    if failures and len(names) > 1:
        print("Failed checks:", *failures, sep="\n")
    print(f"\n{codes.count(0)} of {len(codes)} passed, {codes.count(1)} failed, {codes.count(2)} could not run")
    return max(codes)


def sealed(argv):
    base = os.environ.get("BSB_TMP") or os.environ.get("TMPDIR") or "/var/tmp"
    work = pathlib.Path(tempfile.mkdtemp(prefix="bsb-suite.", dir=base)).resolve()
    bins = argv[1]
    try:
        if argv[-1] == "test_localhost_resolving_to_public_is_refused":
            hosts_text = "45.10.10.1 localhost\n"
        else:
            hosts_text = "127.0.0.1 localhost\n::1 localhost\n"
        if argv[-1] == "test_github_login_door":
            hosts_text += "45.10.10.99 github.com api.github.com\n"
        (work / "hosts").write_text(
            hosts_text
            + "".join(f"{ip} {h}\n" for h, ip in {**HOSTS, **OWN_HOSTS}.items())
            + "".join(f"{ip} {h}\n" for ip, h in EXTRA_HOSTS)
        )
        (work / "nsswitch").write_text("hosts: files\npasswd: files\ngroup: files\n")
        (work / "host.conf").write_text("multi on\n")
        me = str(pathlib.Path(__file__).resolve())
        extra_binds = []
        setup_extra = "printf 22 > /proc/sys/net/ipv4/ip_unprivileged_port_start"
        if argv[-1] in ("test_box_ssh_scp_git_and_host_keys", "test_allow_device_opens_ip_and_ssh_config_alias", "test_ssh_refusal_messages_cover_all_causes", "test_box_ssh_preserves_system_trust_and_revoked_keys", "test_ssh_in_the_box_says_why_this_computer_is_refused"):
            (work / "sys_ssh_d").mkdir()
            (work / "sys_ssh_config").write_text("Include /etc/ssh/ssh_config.d/*.conf\n")
            (work / "sys_ssh_d" / "20-keepalive.conf").write_text("Host *\n  ServerAliveInterval 15\n")
            if argv[-1] == "test_box_ssh_preserves_system_trust_and_revoked_keys":
                (work / "sys_ssh_d" / "10-trust.conf").write_text("Host *\n  StrictHostKeyChecking yes\n  UserKnownHostsFile /w/t1/proj/custom_known_hosts\n")
                extra_binds += ["--ro-bind", str(work / "sys_ssh_config"), "/etc/ssh/ssh_config",
                                "--bind", str(work / "sys_ssh_d"), "/etc/ssh/ssh_config.d"]
            else:
                extra_binds += ["--ro-bind", str(work / "sys_ssh_config"), "/etc/ssh/ssh_config",
                                "--ro-bind", str(work / "sys_ssh_d"), "/etc/ssh/ssh_config.d"]
        if argv[-1] in ("test_box_has_no_tailscale_socket_and_commands_refuse_in_box", "test_box_isolation_and_not_there_controls"):
            (work / "run_ts").mkdir()
            extra_binds += ["--bind", str(work / "run_ts"), "/run/tailscale"]
        if argv[-1] == "test_box_starts_without_openssh_and_still_detects_box":
            ro_etc = work / "ro_etc"; ro_etc.mkdir()
            shutil.copy("/etc/ld.so.cache", ro_etc / "ld.so.cache")
            shutil.copy("/etc/passwd", ro_etc / "passwd")
            shutil.copy("/etc/group", ro_etc / "group")
            shutil.copy(work / "hosts", ro_etc / "hosts")
            shutil.copy(work / "nsswitch", ro_etc / "nsswitch.conf")
            shutil.copy(work / "host.conf", ro_etc / "host.conf")
            etc_binds = ["--ro-bind", str(ro_etc), "/etc"]
        else:
            # A nested box can have anonymous, unlinked system files.
            # Give bwrap ordinary files with identical contents to bind.
            shutil.copyfile("/etc/passwd", work / "passwd")
            shutil.copyfile("/etc/group", work / "group")
            shutil.copyfile("/etc/ld.so.cache", work / "ld.so.cache")
            passwd_src = str(work / "passwd")
            if argv[-1] in ("test_allow_device_opens_ip_and_ssh_config_alias", "test_box_ssh_preserves_system_trust_and_revoked_keys"):
                (work / "passwd").write_text("root:x:0:0::/root:/bin/sh\ntestuser:x:1000:1000::/w/t1/home:/bin/sh\n")
                passwd_src = str(work / "passwd")
            hosts_bind = "--bind" if argv[-1] == "test_pinned_dns_lookup_bypasses_cache" else "--ro-bind"
            etc_binds = [
                "--ro-bind", str(work / "ld.so.cache"), "/etc/ld.so.cache", "--ro-bind", passwd_src, "/etc/passwd", "--ro-bind", str(work / "group"), "/etc/group",
                hosts_bind, str(work / "hosts"), "/etc/hosts", "--ro-bind", str(work / "nsswitch"), "/etc/nsswitch.conf",
                "--ro-bind", str(work / "host.conf"), "/etc/host.conf",
            ]
        inner = ["bwrap", "--unshare-user", "--uid", "1000", "--gid", "1000", "--dev-bind", "/", "/", "--proc", "/proc",
                 "--die-with-parent", "--", PY, "-B", me, "--inside", "/w", *argv]
        cmd = ["bwrap", "--unshare-user", "--unshare-net", "--unshare-pid", "--uid", "0", "--gid", "0", "--cap-add", "ALL",
               "--die-with-parent", "--clearenv", "--setenv", "PATH", "/usr/bin", "--setenv", "LANG", "C.UTF-8",
               "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib", "/lib64",
               "--dir", "/run/systemd/resolve", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
               "--ro-bind", str(ROOT), str(ROOT), "--ro-bind", bins, bins, "--bind", str(work), "/w",
               *etc_binds, *extra_binds,
               "--", "sh", "-c", f'{setup_extra} && exec "$@"', "sh", PY, "-B", me, "--network", *inner]
        r = subprocess.run(cmd, timeout=LONG.get(argv[-1], 120), capture_output=True, text=True)
        return (r.returncode if r.returncode in (0, 1) else 2), r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        return 2, "CANNOT RUN: a test took over 2 minutes\n"
    finally:
        shutil.rmtree(work, onexc=lambda f, path, x: print(f"warning: could not clean up {path}: {x}", file=sys.stderr))


# ---------- the made-up internet ----------
def others():
    """Every made-up address that is not this computer."""
    return list(dict.fromkeys(ip for ip in list(HOSTS.values()) + EXTRA_V4 if ip != "127.0.0.1"))


def ip_cmd(*a):
    subprocess.run(["ip", *a], check=True, stdin=subprocess.DEVNULL)


def plug(dev, addr, addr6):
    ip_cmd("addr", "add", f"{addr}/30", "dev", dev)
    ip_cmd("-6", "addr", "add", f"{addr6}/64", "dev", dev, "nodad")
    ip_cmd("link", "set", dev, "up")


def network(cmd):
    """Runs as root in this computer's namespace. Makes the other machines' namespace and the cable to it,
    leaves a helper there that hands out listening sockets, then becomes `cmd`."""
    here, there = socket.socketpair()
    pid = os.fork()
    if pid == 0:
        here.close()
        os.unshare(os.CLONE_NEWNET)
        there.send(b"n")
        if there.recv(1) != b"g": os._exit(2)
        ip_cmd("link", "set", "lo", "up")
        plug("veth1", LINK[1], LINK6[1])
        for a in others(): ip_cmd("addr", "add", f"{a}/{128 if ':' in a else 32}", "dev", "lo")
        ip_cmd("route", "add", "default", "via", LINK[0])
        ip_cmd("-6", "route", "add", "default", "via", LINK6[0])
        there.send(b"r")
        serve_listeners(there)
        os._exit(0)
    there.close()
    if here.recv(1) != b"n": return 2
    ip_cmd("link", "add", "veth0", "type", "veth", "peer", "name", "veth1", "netns", str(pid))
    plug("veth0", LINK[0], LINK6[0])
    for a in OWN: ip_cmd("addr", "add", f"{a}/{128 if ':' in a else 32}", "dev", "lo")
    here.send(b"g")
    if here.recv(1) != b"r": return 2
    for a in others():
        if ":" in a: ip_cmd("-6", "route", "add", f"{a}/128", "via", LINK6[1], "dev", "veth0")
        else: ip_cmd("route", "add", f"{a}/32", "via", LINK[1], "dev", "veth0")
    os.dup2(here.fileno(), PEER_FD)
    os.execvp(cmd[0], cmd)


def serve_listeners(chan):
    """In the other namespace: one request, one listening socket passed back. Ends when the test does."""
    while True:
        req = chan.recv(1000)
        if not req: return
        ip, port, rcvbuf = json.loads(req)
        try:
            s = bound(ip, port, rcvbuf)
            socket.send_fds(chan, [b"ok"], [s.fileno()])
            s.close()
        except OSError as x:
            chan.send(f"error: {x}".encode())


def bound(ip, port, rcvbuf):
    s = socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM)
    if rcvbuf: s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((ip, port)); s.listen(64)
    return s


PEER_LOCK = threading.Lock()


def listener(ip, port, rcvbuf=0):
    """A listening socket at `ip`: in this namespace when the address is this computer's, else in the other one."""
    if ip in OWN or ipaddress.ip_address(ip).is_loopback: return bound(ip, port, rcvbuf)
    with PEER_LOCK, socket.socket(fileno=os.dup(PEER_FD)) as chan:
        chan.send(json.dumps([ip, port, rcvbuf]).encode())
        msg, fds, _, _ = socket.recv_fds(chan, 1000, 1)
    if msg != b"ok" or len(fds) != 1: raise Broken(f"could not listen on {ip}:{port}: {msg!r}")
    s = socket.socket(fileno=fds[0]); s.settimeout(None)
    return s


class Sshd:
    """The real OpenSSH server on another machine, one `sshd -i` per connection."""
    def __init__(self, e, ip, *options):
        self.s, self.log, self.procs = listener(ip, 22), open(e.dir / f"sshd-{ip}.log", "ab"), e.procs
        self.cmd = ["/usr/bin/sshd", "-i", "-e", "-f", "/dev/null"]
        for o in options: self.cmd += ["-o", o]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try: c, _ = self.s.accept()
            except OSError: break
            with c: self.procs.append(subprocess.Popen(self.cmd, stdin=c, stdout=c, stderr=self.log))

class Server:
    """Counts connections and bytes, and answers `got N` when the client stops sending."""
    def __init__(self, ip, port=4443, slow=0.0, send=0):
        self.conns, self.open, self.data, self.slow, self.send = 0, 0, bytearray(), slow, send
        self.lock = threading.Condition()
        # A slow server also takes little at a time, so the gate has to hold data back.
        self.s = listener(ip, port, 32768 if slow else 0)
        self.ip, self.port = self.s.getsockname()[:2]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try: c, _ = self.s.accept()
            except OSError: return
            with self.lock:
                self.conns += 1
                self.open += 1
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        try:
            if self.slow: time.sleep(1)
            if self.send: c.sendall(pattern(self.send))
            while True:
                d = c.recv(65536)
                if not d: break
                with self.lock:
                    self.data += d
                    n = len(self.data)
                    done = self.data.endswith(b"END")
                if self.slow: time.sleep(self.slow)
                if done: c.sendall(b"got %d" % n)
        except OSError: pass
        finally:
            c.close()
            with self.lock:
                self.open -= 1
                self.lock.notify_all()

    def wait_idle(self, wait=3.0):
        with self.lock: return self.lock.wait_for(lambda: self.open == 0, timeout=wait)

    def reset(self):
        with self.lock: self.conns, self.data = 0, bytearray()

    def close(self):
        try: self.s.close()
        except OSError: pass


def pattern(n):
    """n bytes that never repeat at a block boundary, so swapped or damaged data shows."""
    return b"".join(b"%08d" % i for i in range(n // 8 + 1))[:n]


def hello(name):
    """A small, valid TLS ClientHello. name=None leaves the server name out."""
    ext = b""
    if name is not None:
        n = name.encode(); entry = b"\0" + struct.pack(">H", len(n)) + n
        body = struct.pack(">H", len(entry)) + entry
        ext = struct.pack(">HH", 0, len(body)) + body
    ext += struct.pack(">HH", 43, 3) + b"\x02\x03\x04"
    b = b"\x03\x03" + b"r" * 32 + b"\0" + struct.pack(">H", 2) + b"\x13\x01" + b"\x01\x00" + struct.pack(">H", len(ext)) + ext
    hs = b"\x01" + struct.pack(">I", len(b))[1:] + b
    return b"\x16\x03\x01" + struct.pack(">H", len(hs)) + hs


class Env:
    """One test's private folder, gate and settings."""
    n = 0

    def __init__(self, work, bins, rules=RULES, start=True, apps=("claude", "codex")):
        Env.n += 1; self.apps = apps
        self.dir = work / f"t{Env.n}"; self.bin = bins; self.procs = []
        self.home, self.run = self.dir / "home", self.dir / "run"
        if len(self.sock("claude")) > 100: raise Broken("the temporary folder's path is too long for a socket")
        (self.run / "bloodfw").mkdir(parents=True, mode=0o700); (self.home / ".config/bloodfw").mkdir(parents=True)
        self.rules = self.home / ".config/bloodfw/rules"; self.logf = self.dir / "gate.jsonl"; self.logf.touch()
        if rules is not None: self.rules.write_text(rules)
        self.env = {"PATH": f"{bins}:/usr/bin", "HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.run), "LANG": "C.UTF-8",
                    "BLOODFW_RULES": str(self.rules), "BLOODFW_LOG": str(self.logf)}
        self.mark = 0
        if start:
            self.start()
            if not self.up(): raise Broken("the test gate did not start: " + (self.dir / "gate.err").read_text())

    def sock(self, app): return str(self.run / "bloodfw" / f"{app}.sock")

    def start(self):
        out, err = open(self.logf, "ab"), open(self.dir / "gate.err", "ab")
        self.began = time.time()
        self.gate = subprocess.Popen([f"{self.bin}/bloodfw-gate", str(self.rules), *[f"{a}=unix:{self.sock(a)}" for a in self.apps]],
                                     env=self.env, stdout=out, stderr=err)
        self.procs.append(self.gate)

    def up(self, wait=3.0):
        end = time.time() + wait
        while time.time() < end:
            if self.gate.poll() is not None: return False
            try:
                # Every socket, not only the first: the gate opens them one after another.
                for app in self.apps:
                    with socket.socket(socket.AF_UNIX) as s: s.connect(self.sock(app))
                # The gate publishes its state just after its sockets open; until then `status` says stopped.
                if (self.run / "bloodfw/state.json").stat().st_mtime < self.began - 0.05: raise OSError("state not published yet")
                return True
            except OSError: time.sleep(0.02)
        return False

    def connect(self, target, app="claude", wait=8):
        """Asks the gate for a tunnel. Returns (status, socket)."""
        s = socket.socket(socket.AF_UNIX); s.settimeout(wait); s.connect(self.sock(app))
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        r = b""
        while b"\r\n\r\n" not in r:
            try: d = s.recv(1)
            except TimeoutError: raise AssertionError(f"{target}: the gate did not answer in {wait} s")
            if not d: break
            r += d
        return (int(r.split()[1]) if r else 0), s

    def fetch(self, host, app="claude", sni="same", payload=b"hiEND"):
        """Opens a tunnel, says hello, sends payload. Returns (status, reply)."""
        st, s = self.connect(f"{host}:4443", app)
        if st != 200: s.close(); return st, b""
        return st, self.say(s, hello(host if sni == "same" else sni) + payload)

    @staticmethod
    def say(s, data):
        """Sends data. Returns the reply, or b"" if the gate closed the tunnel. A hang is a failure, not a refusal."""
        s.settimeout(5)
        try: s.sendall(data); return s.recv(100)
        except ConnectionError: return b""
        except TimeoutError: raise AssertionError("the tunnel hung instead of answering or closing")
        finally: s.close()

    def fresh(self): self.mark = self.logf.stat().st_size

    def log(self, **want):
        """The first log line since fresh() that matches."""
        end = time.time() + 3
        while time.time() < end:
            text = self.logf.read_bytes()[self.mark:].decode()
            for l in text.splitlines():
                try: d = json.loads(l)
                except ValueError: continue
                if all(d.get(k) in v if isinstance(v, tuple) else d.get(k) == v for k, v in want.items()): return d
            time.sleep(0.02)
        raise AssertionError(f"no new log line with {want}. New lines:\n{text[-600:]}")

    def cli(self, *a, cwd=None, input=None, **kw):
        return subprocess.run([f"{self.bin}/bloodfw", *a], env={**self.env, **kw}, input=input, capture_output=True, text=True, timeout=30, cwd=cwd or self.home)

    def boxed(self, code, app="claude", cwd=None, **kw):
        """Runs Python code inside the real box."""
        return self.cli("run", app, PY, "-B", "-c", code, cwd=cwd, **kw)

    def stop(self):
        for p in self.procs:
            if p.poll() is None: p.kill()
            p.wait()


TESTS = []
def test(kind, ref=""):
    return lambda f: TESTS.append((kind, ref, f)) or f


def _probe(host, port):
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    with socket.create_connection((bare.rstrip("."), int(port)), 3) as c:
        c.sendall(b"END")
        return c.recv(20)


def refused(e, target, server, app="claude", reason=("rules-shield",)):
    """The server answers directly, yet the gate says 403, logs why, and never contacts it."""
    host, port = target.rsplit(":", 1)
    log_host = (host[1:-1] if host.startswith("[") and host.endswith("]") else host).lower().rstrip(".")
    server.reset()
    try: answer = _probe(host, port)
    except OSError as x: raise Broken(f"control failed: {target} is not reachable without the gate: {x}")
    if answer != b"got 3" or server.conns != 1: raise Broken(f"control failed: {target} is a different server (answer={answer!r}, conns={server.conns})")
    if not server.wait_idle(): raise Broken(f"control failed: {target} did not finish control connection")
    server.reset(); e.fresh()
    st, s = e.connect(target, app); s.close()
    assert st == 403, f"{target}: expected 403, got {st}"
    e.log(app=app, host=log_host, verdict="deny", reason=reason)
    # One more direct connection, accepted in order after any connection the gate might have made.
    try: after = _probe(host, port)
    except OSError as x: raise Broken(f"control failed after refusal: {target}: {x}")
    assert server.conns == 1 and after == b"got 3", f"{target}: the server was contacted"
    server.wait_idle()


def cut(e, host, server, data, reason):
    """The tunnel opens, but what the app says is refused: closed, logged, nothing delivered."""
    server.reset(); e.fresh(); st, s = e.connect(f"{host}:4443"); assert st == 200, st
    got = e.say(s, data); assert got == b"", f"the server answered {got}"
    e.log(host=host, verdict="deny", reason=reason)
    # Direct connection is accepted after any upstream connection; waiting for idle drains all bytes.
    try: after = _probe(host, 4443)
    except OSError as x: raise Broken(f"control failed after cut: {host}: {x}")
    assert server.wait_idle(), "upstream connection stayed open"
    assert server.data == b"END" and after == b"got 3", "data was forwarded"
    # The gate opens one connection before it can read the TLS name; the direct visit above is the other.
    assert server.conns <= 2, f"{host}: {server.conns} connections, expected at most 2"


def works(e, *a):
    """Control: the command line itself works on this folder."""
    r = e.cli("mode", "claude", "shield")
    if r.returncode or "mode claude shield" not in e.rules.read_text(): raise Broken(f"control failed: bloodfw mode does not work: {r}")


REFUSAL = r"\b(refus\w*|cannot|can't|could not|no socket|not running|stopped|unavailable|unknown|invalid|must be|error|missing|broken|not found|denied|failed|bad|unrecognized|not allowed)\b"


def explained(r, *words):
    """A refusal by the program itself: exit 1 or 2, a refusal/cause word, and the expected details."""
    said = (r.stdout + r.stderr).lower()
    assert r.returncode in (1, 2) and re.search(REFUSAL, said) and all(re.search(w, said) for w in words), f"not a clear refusal about {words}: {r}"


# ---------- core ----------
@test("core")
def test_servers_are_reachable_without_the_gate(T):
    for h in ("api.good.test", "web.good.test", "tracker.bad.test"):
        s = socket.create_connection((h, 4443), 3); s.sendall(b"END"); assert s.recv(20) == b"got 3", h; s.close()

@test("core")
def test_the_sealed_box_holds_no_outside_sockets(T):
    mine = T.work / "mine.sock"; socket.socket(socket.AF_UNIX).bind(str(mine))
    def look(*skip):
        r = subprocess.run(["find", "/", "-path", "/proc", "-prune", *skip, "-o", "-type", "s", "-print"], capture_output=True, text=True)
        if r.returncode != 0 or r.stderr: raise Broken(f"socket search failed (exit {r.returncode}): {r.stderr.strip()}")
        return r.stdout.splitlines()
    if str(mine) not in look(): raise Broken("control failed: the search does not find a socket that is there")
    found = look("-o", "-path", str(T.work), "-prune"); assert not found, found

@test("core")
def test_shield_lets_normal_sites_through(T):
    e = T.env()
    for h, srv in (("api.good.test", T.api), ("web.good.test", T.web)):
        srv.reset(); st, r = e.fetch(h); assert st == 200 and r.startswith(b"got "), (h, st, r); assert srv.conns == 1
        e.log(app="claude", host=h, verdict="allow")

@test("core")
def test_shield_blocks_trackers(T):
    e = T.env(); refused(e, "tracker.bad.test:4443", T.tracker, reason=("rules-shield",))
    refused(e, "TRACKER.bad.test.:4443", T.tracker, reason=("rules-shield",))

@test("core")
def test_strict_allows_only_listed_hosts(T):
    e = T.env(); refused(e, "web.good.test:4443", T.web, app="codex", reason=("rules-strict",))
    st, r = e.fetch("api.good.test", app="codex"); assert st == 200 and r.startswith(b"got "), (st, r)

@test("core")
def test_wrong_tls_name_sends_nothing(T):
    e = T.env(); cut(e, "api.good.test", T.api, hello("tracker.bad.test") + b"hiEND", "sni-mismatch")

@test("core")
def test_offline_and_off(T):
    e = T.env("mode * shield\nmode claude offline\nmode codex off\ndeny * tracker.bad.test\n")
    refused(e, "api.good.test:4443", T.api, reason=("rules-offline",))
    st, r = e.fetch("tracker.bad.test", app="codex"); assert st == 200 and r.startswith(b"got ")

@test("core")
def test_new_rules_apply_within_two_seconds(T):
    e = T.env(); assert e.fetch("web.good.test")[0] == 200
    tmp = e.rules.with_suffix(".new"); tmp.write_text(RULES + "deny claude web.good.test\n"); tmp.rename(e.rules); time.sleep(2)
    refused(e, "web.good.test:4443", T.web, reason=("rules-shield",))

@test("core")
def test_broken_reload_keeps_old_rules(T):
    e = T.env(); e.rules.write_text("nonsense\n"); time.sleep(2)
    assert "rules-rejected-kept-old" in e.logf.read_text()
    refused(e, "tracker.bad.test:4443", T.tracker); assert e.fetch("api.good.test")[0] == 200

@test("core")
def test_plain_private_addresses_are_closed(T):
    e = T.env(); refused(e, f"127.0.0.1:{T.local.port}", T.local); refused(e, f"localhost:{T.local.port}", T.local)
    refused(e, "10.9.9.9:4443", T.lan)

@test("core")
def test_local_rule_opens_one_port_for_one_app(T):
    e = T.env(f"no-blocklist\nmode * shield\nlocal claude {T.local.port}\n"); T.local.reset()
    st, s = e.connect(f"127.0.0.1:{T.local.port}"); assert st == 200; s.sendall(b"END"); assert s.recv(20) == b"got 3"; s.close()
    refused(e, f"127.0.0.1:{T.local2.port}", T.local2); refused(e, f"127.0.0.1:{T.local.port}", T.local, app="codex")

@test("core")
def test_big_upload_to_a_slow_server_arrives_whole(T):
    e = T.env(); srv = Server("45.10.10.1", 8443, slow=0.0005)
    st, s = e.connect("api.good.test:8443"); assert st == 200; s.settimeout(40)
    # More than the kernel will buffer, so the gate itself has to hold back.
    body = hello("api.good.test") + pattern(12_000_000) + b"END"
    try: s.sendall(body); got = s.recv(50)
    except OSError as x: raise AssertionError(f"the upload broke: {x}")
    assert got == b"got %d" % len(body), f"the upload broke: {got}"
    assert srv.data == body, "the upload arrived damaged"; s.close()

@test("core")
def test_big_download_arrives_whole(T):
    e = T.env(); Server("45.10.10.1", 9443, send=3_000_000); got = bytearray()
    st, s = e.connect("api.good.test:9443"); assert st == 200; s.sendall(hello("api.good.test"))
    while len(got) < 3_000_000:
        d = s.recv(65536); assert d, f"cut off after {len(got)} bytes"; got += d
    s.close(); assert got == pattern(3_000_000), "the download arrived damaged"

@test("core")
def test_bad_request_is_refused_and_gate_survives(T):
    e = T.env()
    for junk in (b"GET / HTTP/1.1\r\n\r\n", b"CONNECT :4443 HTTP/1.1\r\n\r\n", b"CONNECT a:99999 HTTP/1.1\r\n\r\n", b"\0" * 9000):
        s = socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(e.sock("claude")); s.sendall(junk); assert b"400" in s.recv(100), junk[:20]; s.close()
    assert e.fetch("api.good.test")[0] == 200

@test("core")
def test_box_reaches_the_internet_only_through_the_gate(T):
    e = T.env(); T.api.reset()
    direct = "import socket\ntry: socket.create_connection(('45.10.10.1',4443),3); print('OPEN')\nexcept OSError as x: print('closed')"
    out = subprocess.run([PY, "-c", direct], capture_output=True, text=True).stdout
    assert out.strip() == "OPEN", "control failed: the server is not reachable outside the box"
    r = e.boxed(direct); assert r.stdout.strip() == "closed", (r.stdout, r.stderr)
    ask = ("import socket\nfor h in ('api.good.test','tracker.bad.test'):\n s=socket.create_connection(('127.0.0.1',18080),5)\n"
           " s.sendall(f'CONNECT {h}:4443 HTTP/1.1\\r\\nHost: {h}:4443\\r\\n\\r\\n'.encode()); print(s.recv(100).split()[1].decode())")
    r = e.boxed(ask); assert r.stdout.split() == ["200", "403"], (r.stdout, r.stderr)

@test("core")
def test_box_sees_only_its_own_gate_socket(T):
    e = T.env(); r = e.boxed(f"import os; print(sorted(x for x in os.listdir({str(e.run / 'bloodfw')!r}) if x.endswith('.sock')))")
    assert r.stdout.strip() == "['claude.sock']", (r.stdout, r.stderr)

@test("core")
def test_box_stays_offline_when_the_gate_dies(T):
    ask = ("def ask():\n import socket\n try:\n  s=socket.create_connection(('127.0.0.1',18080),3); s.settimeout(3)\n"
           "  s.sendall(b'CONNECT api.good.test:4443 HTTP/1.1\\r\\nHost: api.good.test:4443\\r\\n\\r\\n'); return 'online' if b' 200 ' in s.recv(50) else 'offline'\n except OSError: return 'offline'\n")
    e = T.env(); proj = e.dir / "proj"; proj.mkdir()
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    flag = proj / "gate-is-dead"
    # An app that is already running: online first, offline once the gate is gone.
    code = ask + f"import os,time\nprint(ask(),flush=True)\nend=time.time()+10\nwhile not os.path.exists({str(flag)!r}) and time.time()<end: time.sleep(.02)\nprint(ask())"
    p = subprocess.Popen([f"{e.bin}/bloodfw", "run", "claude", PY, "-B", "-c", code], env=e.env, stdout=subprocess.PIPE, text=True, cwd=proj); e.procs.append(p)
    first = p.stdout.readline().strip()
    if first != "online": raise Broken(f"control failed: the boxed app was not online first: {first!r}")
    e.gate.kill(); e.gate.wait(); flag.touch(); assert p.communicate(timeout=20)[0].strip() == "offline"
    # An app started afterwards: it is offline, or the launcher refuses to start it.
    r = e.boxed(ask + "print('started', ask())")
    if "started" in r.stdout: assert r.stdout.strip() == "started offline", r
    else: explained(r, "gate")

@test("core")
def test_run_without_a_gate_refuses(T):
    e = T.env(start=False); r = e.cli("run", "claude", "echo", "RAN"); assert "RAN" not in r.stdout, r; explained(r, "gate")

@test("core")
def test_mode_command(T):
    e = T.env(); r = e.cli("mode", "claude", "offline"); assert r.returncode == 0, r
    t = e.rules.read_text(); assert "mode claude offline" in t and "deny * tracker.bad.test" in t
    explained(e.cli("mode", "claude", "sideways"), "shield", "offline"); assert e.rules.read_text() == t
    e.rules.write_text("broken\n"); explained(e.cli("mode", "claude", "off"), "rules"); assert e.rules.read_text() == "broken\n"

@test("core")
def test_mcp_answers_and_cannot_change_rules(T):
    e = T.env(); before = e.rules.read_text()
    ask = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
           {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "check_host", "arguments": {"app": "claude", "host": "tracker.bad.test"}}},
           {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "set_mode", "arguments": {"app": "claude", "mode": "off"}}}]
    r = subprocess.run([f"{e.bin}/bloodfw-mcp"], input="".join(json.dumps(a) + "\n" for a in ask), env=e.env, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r
    a = {d["id"]: d for d in map(json.loads, r.stdout.splitlines())}; assert sorted(a) == [1, 2, 3, 4], r.stdout
    for k in (1, 2, 3):
        assert "result" in a[k] and "error" not in a[k], a[k]
    assert a[1]["result"]["protocolVersion"] == "2025-06-18", a[1]
    names = [t["name"] for t in a[2]["result"]["tools"]]
    assert "check_host" in names and not [n for n in names if "set" in n or "write" in n], names
    content = a[3]["result"].get("content")
    assert isinstance(content, list) and content, a[3]
    text = "".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    assert "BLOCKED" in text, a[3]
    err = a[4].get("error")
    assert "result" not in a[4] and isinstance(err, dict) and err.get("code") == -32602 and "unknown tool" in err.get("message", ""), a[4]
    assert e.rules.read_text() == before


@test("core")
def test_loopback_is_closed_however_it_is_written(T):
    e = T.env(); bad = []; srvs = []
    try:
        for h in ("127.1", "2130706433", "127.0.1", "0x7f000001", "0177.0.0.1", "0"):
            srv = Server("127.0.0.1", 0); srvs.append(srv)
            try: refused(e, f"{h}:{srv.port}", srv, reason=("rules-shield", "private-address"))
            except AssertionError as x: bad.append(str(x).splitlines()[0])
    finally:
        for srv in srvs: srv.close()
    assert not bad, "; ".join(bad)

@test("core")
def test_name_pointing_at_a_private_address_is_refused(T): refused(T.env(), "sneaky.good.test:4443", T.lan, reason=("rules-shield", "private-address"))

@test("core")
def test_tailscale_range_is_private(T):
    e = T.env(); refused(e, "100.64.0.9:4443", T.tail, reason=("rules-shield", "private-address")); refused(e, "tailnet.good.test:4443", T.tail, reason=("rules-shield", "private-address"))

@test("core")
def test_deny_beats_local(T):
    refused(T.env(f"mode * shield\nlocal claude {T.local.port}\ndeny claude localhost\n"), f"localhost:{T.local.port}", T.local)

@test("core")
def test_gate_refuses_to_start_without_rules(T):
    bad = []
    unreadable = None
    for name, text in (("missing", None), ("empty", ""), ("comments only", "# nothing\n\n"), ("no blocklist", "mode * shield\nallow claude api.good.test\n"), ("malformed", "bogus line\n")):
        e = T.env(text, start=False); e.start()
        try: code = e.gate.wait(5)
        except subprocess.TimeoutExpired: bad.append(f"{name}: still running"); continue
        why = (e.dir / "gate.err").read_text()
        if not 0 < code < 126 or "rules" not in why: bad.append(f"{name}: exit {code}, said {why!r}")
        if os.path.exists(e.sock("claude")): bad.append(f"{name}: opened listener socket")
    e = T.env(RULES, start=False); e.rules.chmod(0o000); unreadable = e.rules
    try:
        e.start()
        try: code = e.gate.wait(5)
        except subprocess.TimeoutExpired: bad.append("unreadable: still running"); code = None
        if code is not None:
            why = (e.dir / "gate.err").read_text()
            if not 0 < code < 126 or "rules" not in why: bad.append(f"unreadable: exit {code}, said {why!r}")
            if os.path.exists(e.sock("claude")): bad.append("unreadable: opened listener socket")
    finally:
        if unreadable: unreadable.chmod(0o644)
    assert not bad, bad

@test("core")
def test_emptied_rules_keep_the_block_list(T):
    e = T.env(); e.rules.write_text(""); time.sleep(2); refused(e, "tracker.bad.test:4443", T.tracker)

@test("core")
def test_mode_never_invents_a_rules_file(T):
    e = T.env(start=False); works(e); e.rules.unlink()
    r = e.cli("mode", "claude", "strict"); assert not e.rules.exists(), f"it wrote a new file: {e.rules.read_text()!r}"; explained(r, "rules")

@test("core")
def test_mode_refuses_unknown_apps(T):
    e = T.env(start=False); works(e); before = e.rules.read_text()
    r = e.cli("mode", "claud", "strict"); assert e.rules.read_text() == before, "it saved a mode for an unknown app"; explained(r, "claud", "unknown|invalid|not found|no such|unrecognized")

@test("core")
def test_ipv4_private_ranges_refused_and_neighbors_work(T):
    e = T.env(); srvs = []
    try:
        for ip in ("169.254.1.9", "172.16.0.9", "192.168.1.9"):
            srv = Server(ip, 0); srvs.append(srv)
            refused(e, f"{ip}:{srv.port}", srv, reason=("rules-shield", "private-address"))
        for ip in ("224.0.0.1", "240.0.0.1", "0.0.0.1"):
            e.fresh(); st, s = e.connect(f"{ip}:4443"); s.close()
            assert st == 403, f"{ip}: expected 403, got {st}"
            e.log(app="claude", host=ip, verdict="deny", reason=("rules-shield", "private-address"))
        # The neighbors are public: closed until a rule names the address and port, then open.
        for ip in ("100.63.255.254", "100.128.0.1", "172.15.255.254", "172.32.0.1", "192.167.255.254", "192.169.0.1"):
            srv = Server(ip, 0); srvs.append(srv)
            refused(e, f"{ip}:{srv.port}", srv, reason="ip-needs-rule")
            e2 = T.env(RULES + f"allow claude {ip} {srv.port}\n"); srv.reset()
            st, s = e2.connect(f"{ip}:{srv.port}"); assert st == 200, (ip, st)
            s.sendall(b"END"); assert s.recv(20) == b"got 3", ip; s.close(); e2.stop()
    finally:
        for srv in srvs: srv.close()

@test("core")
def test_ipv6_private_ranges_refused_and_public_works(T):
    e = T.env(); srvs = []
    try:
        lo6 = Server("::1", 0); ula6 = Server("fd00::1", 0); pub6 = Server("2606:4700::1", 4443)
        srvs.extend([lo6, ula6, pub6])
        refused(e, f"[::1]:{lo6.port}", lo6, reason=("rules-shield", "private-address"))
        refused(e, f"[fd00::1]:{ula6.port}", ula6, reason=("rules-shield", "private-address"))
        refused(e, "priv6.good.test:4443", Server("fd00::1", 4443), reason=("rules-shield", "private-address"))
        for h in ("::", "fe80::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.9.9.9"):
            e.fresh(); st, s = e.connect(f"[{h}]:4443"); s.close()
            assert st == 403, f"[{h}]: expected 403, got {st}"
            e.log(app="claude", verdict="deny", reason=("rules-shield", "private-address"))
        # Public IPv6 by address needs a rule; by DNS name it works as before.
        refused(e, "[2606:4700::1]:4443", pub6, reason="ip-needs-rule")
        e2 = T.env(RULES + "allow claude 2606:4700::1 4443\n"); pub6.reset()
        st, s = e2.connect("[2606:4700::1]:4443"); assert st == 200, st
        s.sendall(b"END"); assert s.recv(20) == b"got 3"; s.close()
        st, r = e.fetch("pub6.good.test"); assert st == 200 and r.startswith(b"got "), (st, r)
    finally:
        for srv in srvs: srv.close()

@test("core")
def test_mixed_public_and_private_dns_connects_only_to_public(T):
    e = T.env()
    for h in ("mix-priv-first.good.test", "mix-pub-first.good.test"):
        T.api.reset(); T.lan.reset()
        st, r = e.fetch(h); assert st == 200 and r.startswith(b"got "), (h, st, r)
        assert T.api.conns == 1 and T.lan.conns == 0, (h, T.api.conns, T.lan.conns)
    # When the public answer fails (nothing listening on 45.10.10.99:4443), never fall back to the private one.
    T.lan.reset()
    st, s = e.connect("mix-pub-down.good.test:4443"); s.close()
    assert st == 502, f"expected 502 when public fails, got {st}"
    assert T.lan.conns == 0, "fell back to private address after public failed"

@test("core")
def test_dns_cache_rechecks_rules_within_two_seconds(T):
    e = T.env("mode * shield\nmode claude off\ndeny * tracker.bad.test\n")
    T.lan.reset()
    st, r = e.fetch("sneaky.good.test"); assert st == 200 and r.startswith(b"got "), (st, r)
    # Remove the Off exception while DNS entry is still cached (60s TTL).
    tmp = e.rules.with_suffix(".new"); tmp.write_text(RULES); tmp.rename(e.rules); time.sleep(2)
    refused(e, "sneaky.good.test:4443", T.lan, reason=("rules-shield", "private-address"))

@test("core")
def test_deny_beats_allow_and_off_permits_private(T):
    for rules in (
        "mode * shield\nallow claude 10.9.9.9 4443\ndeny * 10.9.9.9\n",
        "mode * strict\ndeny * 10.9.9.9\nallow claude 10.9.9.9 4443\n",
    ):
        refused(T.env(rules), "10.9.9.9:4443", T.lan, reason=("rules-shield", "rules-strict"))
    e = T.env("mode * shield\nmode codex off\ndeny * tracker.bad.test\ndeny * 10.9.9.9\n")
    T.tracker.reset(); T.lan.reset()
    st, r = e.fetch("tracker.bad.test", app="codex"); assert st == 200 and r.startswith(b"got ")
    st, s = e.connect("10.9.9.9:4443", app="codex"); assert st == 200; s.sendall(b"END"); assert s.recv(20) == b"got 3"; s.close()

@test("core")
def test_local_rule_opens_only_loopback_not_other_dns_names(T):
    e = T.env(f"no-blocklist\nmode * shield\nlocal claude {T.local.port}\n")
    st, s = e.connect(f"localhost:{T.local.port}"); assert st == 200; s.sendall(b"END"); assert s.recv(20) == b"got 3"; s.close()
    refused(e, f"loopalias.good.test:{T.local.port}", T.local, reason=("rules-shield", "private-address"))
    refused(e, "10.9.9.9:4443", T.lan, reason=("rules-shield", "private-address"))

@test("core")
def test_four_field_private_allow_and_old_allow_warning(T):
    lan2 = Server("10.9.9.9", 0)
    try:
        e = T.env("no-blocklist\nmode * shield\nallow claude 10.9.9.9 4443\nallow claude sneaky.good.test\nallow claude *.good.test\n")
        st, s = e.connect("10.9.9.9:4443"); assert st == 200; s.sendall(b"END"); assert s.recv(20) == b"got 3"; s.close()
        refused(e, f"10.9.9.9:{lan2.port}", lan2)
        refused(e, "10.9.9.9:4443", T.lan, app="codex")
        refused(e, "sneaky.good.test:4443", T.lan, reason=("rules-shield", "private-address"))
        # Old 3-field private IP allow still works on all ports and warns on CLI.
        e2 = T.env("no-blocklist\nmode * shield\nallow claude 10.9.9.9\n")
        lan2.reset()
        st, s = e2.connect(f"10.9.9.9:{lan2.port}"); assert st == 200; s.sendall(b"END"); assert s.recv(20) == b"got 3"; s.close()
        r = e2.cli("status"); assert r.returncode == 0 and "warning:" in r.stdout.lower() and "10.9.9.9" in r.stdout, r
    finally:
        lan2.close()

@test("core")
def test_bad_reloads_keep_old_and_recover_within_two_seconds(T):
    e = T.env()
    for name, action in (
        ("missing", lambda: e.rules.unlink()),
        ("empty", lambda: e.rules.write_text("")),
        ("unreadable", lambda: (e.rules.write_text(RULES), e.rules.chmod(0o000))),
        ("comments-only", lambda: (e.rules.chmod(0o644), e.rules.write_text("# only comments\n"))),
        ("no-blocklist", lambda: e.rules.write_text("mode * shield\nallow claude api.good.test\n")),
    ):
        e.fresh(); action(); time.sleep(1.5)
        e.log(event="rules-rejected-kept-old")
        refused(e, "tracker.bad.test:4443", T.tracker)
        assert e.fetch("api.good.test")[0] == 200, name
        if e.rules.exists(): e.rules.chmod(0o644)
    # A later valid file is accepted within 2 seconds.
    e.fresh()
    tmp = e.rules.with_suffix(".new"); tmp.write_text(RULES + "deny claude web.good.test\n"); tmp.rename(e.rules); time.sleep(2)
    e.log(event="rules-loaded")
    refused(e, "web.good.test:4443", T.web)

@test("core")
def test_no_blocklist_keeps_private_protection(T):
    e = T.env("no-blocklist\nmode * shield\n")
    assert e.fetch("api.good.test")[0] == 200
    refused(e, "10.9.9.9:4443", T.lan)
    refused(e, f"127.0.0.1:{T.local.port}", T.local)

@test("core")
def test_cli_refuses_unreadable_and_invalid_rules_unchanged(T):
    e = T.env(start=False); works(e)
    for bad in ("", "# comment\n", "mode * shield\nallow claude api.good.test\n"):
        e.rules.write_text(bad)
        r = e.cli("mode", "claude", "strict"); explained(r, "rules"); assert e.rules.read_text() == bad
    e.rules.write_text(RULES); e.rules.chmod(0o000)
    try:
        r = e.cli("mode", "claude", "strict"); explained(r, "rules")
    finally:
        e.rules.chmod(0o644)
    assert e.rules.read_text() == RULES

@test("core")
def test_concurrent_mode_saves_both_survive(T):
    e = T.env(start=False); works(e)
    pairs = [("claude", "strict", "codex", "offline"), ("gemini", "offline", "grok", "strict"), ("claude", "shield", "cursor-agent", "strict")]
    for a1, m1, a2, m2 in pairs:
        p1 = subprocess.Popen([f"{e.bin}/bloodfw", "mode", a1, m1], env=e.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen([f"{e.bin}/bloodfw", "mode", a2, m2], env=e.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        o1, e1 = p1.communicate(timeout=15); o2, e2 = p2.communicate(timeout=15)
        text = e.rules.read_text()
        assert "deny * tracker.bad.test" in text and "local claude 3773" in text, text
        if p1.returncode == 0 and p2.returncode == 0:
            assert f"mode {a1} {m1}" in text and f"mode {a2} {m2}" in text, text
        else:
            assert (p1.returncode == 0) != (p2.returncode == 0), (p1.returncode, p2.returncode, o1, e1, o2, e2)
            assert "conflict" in (o1 + e1 + o2 + e2).lower(), (o1, e1, o2, e2)

@test("core")
def test_box_reaches_local_3773_through_pass(T):
    srv = Server("127.0.0.1", 3773)
    try:
        e = T.env()
        code = "import socket\ns=socket.create_connection(('127.0.0.1',3773),5); s.sendall(b'END'); print(s.recv(20).decode())"
        r = e.boxed(code, app="claude"); assert r.stdout.strip() == "got 3", (r.stdout, r.stderr)
        r2 = e.boxed("import socket\ntry:\n s=socket.create_connection(('127.0.0.1',3773),2); print('OPEN')\nexcept OSError: print('closed')", app="codex")
        assert r2.stdout.strip() == "closed", (r2.stdout, r2.stderr)
    finally:
        srv.close()

@test("core")
def test_localhost_resolving_to_public_is_refused(T):
    srv = Server("45.10.10.1", 3773)
    try:
        e_shield = T.env("mode * shield\ndeny * tracker.bad.test\nlocal claude 3773\n")
        refused(e_shield, "localhost:3773", srv, app="claude", reason=("rules-shield", "private-address"))
        refused(e_shield, "localhost:4443", T.api, app="claude", reason=("rules-shield", "private-address"))
        e_strict = T.env("mode * strict\ndeny * tracker.bad.test\nlocal claude 3773\n")
        refused(e_strict, "localhost:3773", srv, app="claude", reason=("rules-strict", "private-address"))
    finally:
        srv.close()

@test("core")
def test_old_unusual_private_allows_work_only_for_listed_spelling(T):
    lo = Server("127.0.0.1", 0)
    try:
        rules = "no-blocklist\nmode * shield\nallow claude 127.0.0.01\nallow claude 127.1\nallow claude 10.011.011.011\n"
        e = T.env(rules)
        for target, srv in ((f"127.0.0.01:{lo.port}", lo), (f"127.1:{lo.port}", lo), ("10.011.011.011:4443", T.lan)):
            srv.reset()
            st, s = e.connect(target); assert st == 200, (target, st)
            s.sendall(b"END"); assert s.recv(20) == b"got 3", target; s.close()
        # Unlisted spellings of the same addresses stay closed.
        refused(e, f"127.0.0.1:{lo.port}", lo, reason=("rules-shield", "private-address"))
        refused(e, f"2130706433:{lo.port}", lo, reason=("rules-shield", "private-address"))
        refused(e, "10.9.9.9:4443", T.lan, reason=("rules-shield", "private-address"))
        # CLI warning matches what the gate allows.
        r = e.cli("status")
        assert r.returncode == 0 and all(h in r.stdout for h in ("127.0.0.01", "127.1", "10.011.011.011")), r
    finally:
        lo.close()

@test("core")
def test_run_refuses_bad_rules(T):
    srv = Server("127.0.0.1", 3773)
    try:
        e = T.env()
        good = e.rules.read_text()
        # Missing
        e.rules.unlink()
        r = e.cli("run", "claude", "echo", "RAN"); assert "RAN" not in r.stdout, r; explained(r, "rules")
        # Unreadable
        e.rules.write_text(good); e.rules.chmod(0o000)
        try:
            r = e.cli("run", "claude", "echo", "RAN"); assert "RAN" not in r.stdout, r; explained(r, "rules")
        finally:
            e.rules.chmod(0o644)
        # Invalid UTF-8
        e.rules.write_bytes(b"\xff\xfe\n")
        r = e.cli("run", "claude", "echo", "RAN"); assert "RAN" not in r.stdout, r; explained(r, "rules")
        # Malformed
        e.rules.write_text("bogus line\n")
        r = e.cli("run", "claude", "echo", "RAN"); assert "RAN" not in r.stdout, r; explained(r, "rules")
        # No deny line without no-blocklist
        e.rules.write_text("mode * shield\nallow claude api.good.test\n")
        r = e.cli("run", "claude", "echo", "RAN"); assert "RAN" not in r.stdout, r; explained(r, "rules")
        # Valid file still works with port 3773.
        e.rules.write_text(good)
        code = "import socket\ns=socket.create_connection(('127.0.0.1',3773),5); s.sendall(b'END'); print(s.recv(20).decode())"
        r = e.boxed(code, app="claude"); assert r.stdout.strip() == "got 3", (r.stdout, r.stderr)
    finally:
        srv.close()

@test("core")
def test_readme_example_and_default_rules_load(T):
    default_text = (ROOT / "rules/default.rules").read_text()
    e1 = T.env(default_text, start=False); e1.start()
    assert e1.up(), "rules/default.rules failed to load: " + (e1.dir / "gate.err").read_text()
    assert e1.fetch("api.good.test")[0] == 200
    readme = (ROOT / "README.md").read_text()
    m = re.search(r"Rules live in `~/.config/bloodfw/rules`:\n\n((?:    .*\n)+)", readme)
    assert m, "could not find rules example in README.md"
    example = "\n".join(l[4:] for l in m.group(1).splitlines()) + "\n"
    e2 = T.env(example, start=False); e2.start()
    assert e2.up(), "README.md rules example failed to load: " + (e2.dir / "gate.err").read_text()
    assert e2.fetch("api.good.test")[0] == 200


# ---------- step 5a: SSH, pinned services, box SSH, Tailscale devices ----------

class SshEchoServer:
    """Minimal TCP server for SSH handshake tests: sends optional pre-lines + banner, then echoes client payload."""
    def __init__(self, ip, port=22, banner=b"SSH-2.0-TestSrv\r\n", client_first=False, split_at=0):
        self.ip, self.port, self.banner, self.client_first, self.split_at = ip, port, banner, client_first, split_at
        self.conns, self.open, self.received = 0, 0, bytearray()
        self.lock = threading.Condition()
        self.s = listener(ip, port)
        self.port = self.s.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try: c, _ = self.s.accept()
            except OSError: break
            with self.lock: self.conns += 1; self.open += 1
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _send_banner(self, c):
        if not self.banner: return
        if self.split_at and 0 < self.split_at < len(self.banner):
            c.sendall(self.banner[:self.split_at]); time.sleep(0.03); c.sendall(self.banner[self.split_at:])
        else:
            c.sendall(self.banner)

    def _one(self, c):
        try:
            c.settimeout(4)
            if not self.client_first: self._send_banner(c)
            buf = bytearray()
            while b"\n" not in buf:
                d = c.recv(4096)
                if not d: return
                buf += d
                with self.lock: self.received += d
            if self.client_first: self._send_banner(c)
            nl = buf.index(b"\n")
            tail = bytes(buf[nl + 1:])
            if b"END" in tail:
                c.sendall(b"ECHO:" + tail)
                return
            while True:
                d = c.recv(4096)
                if not d: break
                with self.lock: self.received += d
                tail += d
                if b"END" in tail:
                    c.sendall(b"ECHO:" + tail)
                    break
        except OSError: pass
        finally:
            c.close()
            with self.lock: self.open -= 1; self.lock.notify_all()

    def wait_idle(self, wait=3.0):
        with self.lock: return self.lock.wait_for(lambda: self.open == 0, timeout=wait)

    def reset(self):
        with self.lock: self.conns, self.received = 0, bytearray()

    def close(self):
        try: self.s.close()
        except OSError: pass


def ssh_exchange(e, target, app="claude", client_banner=b"SSH-2.0-TestCli\r\n", payload=b"\x00\x01\xffPINGEND", split_client=0):
    st, s = e.connect(target, app=app)
    if st != 200: s.close(); return st, b""
    s.settimeout(5)
    try:
        if split_client and 0 < split_client < len(client_banner):
            s.sendall(client_banner[:split_client]); time.sleep(0.03); s.sendall(client_banner[split_client:])
        else:
            s.sendall(client_banner)
        got = bytearray()
        while b"\n" not in got:
            d = s.recv(4096)
            if not d: return st, bytes(got)
            got += d
        s.sendall(payload)
        while b"ECHO:" not in got:
            d = s.recv(4096)
            if not d: break
            got += d
        return st, bytes(got)
    except OSError:
        return st, b""
    finally:
        s.close()


@test("core")
def test_ssh_pinned_rule_and_device_changed(T):
    srv1 = SshEchoServer("100.64.0.9", 22)
    srv2 = Server("100.64.0.10", 22)
    srv_pub = Server("45.10.10.1", 22)
    try:
        rules = (
            "mode * strict\n"
            "deny * tracker.bad.test\n"
            "ssh claude devbox.tail-test.ts.net 100.64.0.9\n"
            "ssh claude multi.tail-test.ts.net 100.64.0.9\n"
            "ssh claude moved.tail-test.ts.net 100.64.0.9\n"
            "ssh claude moved-pub.tail-test.ts.net 100.64.0.9\n"
        )
        e = T.env(rules)
        for name in ("devbox.tail-test.ts.net", "DEVBOX.TAIL-TEST.TS.NET."):
            srv1.reset()
            st, out = ssh_exchange(e, f"{name}:22")
            assert st == 200 and b"SSH-2.0-TestSrv\r\n" in out and b"ECHO:\x00\x01\xffPINGEND" in out, (name, st, out)
            assert srv1.conns == 1
        # Moved device (private IP changed): 403 + device-changed + never contacted.
        refused(e, "moved.tail-test.ts.net:22", srv2, app="claude", reason=("device-changed",))
        # Moved device in Shield mode pointing to a public IP: STILL 403 + device-changed!
        e_sh = T.env("mode * shield\ndeny * tracker.bad.test\nssh claude moved-pub.tail-test.ts.net 100.64.0.9\n")
        refused(e_sh, "moved-pub.tail-test.ts.net:22", srv_pub, app="claude", reason=("device-changed",))
        # Multi-answer DNS dials ONLY the pinned IP (100.64.0.9), never 100.64.0.10.
        srv1.reset(); srv2.reset()
        st, out = ssh_exchange(e, "multi.tail-test.ts.net:22")
        assert st == 200 and b"ECHO:" in out, (st, out)
        assert srv1.conns == 1 and srv2.conns == 0, (srv1.conns, srv2.conns)
        # Other app, other port, other name, bare IP stay closed.
        e.fresh(); st, s = e.connect("devbox.tail-test.ts.net:22", app="codex"); s.close()
        assert st == 403, f"other app codex: expected 403, got {st}"
        refused(e, "devbox.tail-test.ts.net:4443", T.tail, app="claude", reason=("rules-strict",))
        refused(e, "otherbox.tail-test.ts.net:22", srv2, app="claude", reason=("rules-strict",))
        e.fresh(); st, s = e.connect("100.64.0.9:22", app="claude"); s.close()
        assert st == 403, f"bare ip without bare rule: expected 403, got {st}"
    finally:
        srv1.close(); srv2.close(); srv_pub.close()


@test("core")
def test_ssh_bare_ip_and_public_host_rules(T):
    srv_ts = SshEchoServer("100.64.0.9", 22)
    srv_lan = SshEchoServer("192.168.1.9", 22)
    srv_pub = SshEchoServer("45.10.10.1", 22)
    try:
        rules = (
            "mode * strict\n"
            "deny * tracker.bad.test\n"
            "ssh claude 100.64.0.9\n"
            "ssh claude 192.168.1.9\n"
            "ssh claude gitpub.good.test\n"
            "ssh claude gitpriv.good.test\n"
        )
        e = T.env(rules)
        for target in ("100.64.0.9:22", "192.168.1.9:22", "gitpub.good.test:22"):
            st, out = ssh_exchange(e, target)
            assert st == 200 and b"ECHO:" in out, (target, st, out)
        # Public-only ssh rule refuses a name that resolves to a private IP.
        srv_ts.reset(); e.fresh()
        st, s = e.connect("gitpriv.good.test:22"); s.close()
        assert st == 403, st
        e.log(app="claude", host="gitpriv.good.test", verdict="deny", reason="private-address")
        assert srv_ts.conns == 0
        # Other app and other port stay closed.
        e.fresh(); st, s = e.connect("100.64.0.9:22", app="codex"); s.close(); assert st == 403
        refused(e, "100.64.0.9:4443", T.tail, app="claude", reason=("rules-strict",))
        # Forbidden SSH addresses and wildcards are rejected at gate startup.
        for bad in (
            "ssh * devbox.tail-test.ts.net 100.64.0.9",
            "ssh claude *.tail-test.ts.net 100.64.0.9",
            "ssh claude 127.0.0.1",
            "ssh claude 127.1",
            "ssh claude 169.254.1.9",
            "ssh claude 224.0.0.1",
            "ssh claude 0.0.0.0",
            "ssh claude 240.0.0.1",
            "ssh claude ::1",
            "ssh claude fe80::1",
        ):
            eb = T.env(f"no-blocklist\nmode * shield\n{bad}\n", start=False); eb.start()
            code = eb.gate.wait(5)
            assert 0 < code < 126, (bad, code)
    finally:
        srv_ts.close(); srv_lan.close(); srv_pub.close()


@test("core")
def test_ssh_deny_offline_modes_and_removal_with_dns_cache(T):
    srv = SshEchoServer("100.64.0.9", 22)
    try:
        # Deny beats ssh in Shield and Strict (by name and by IP).
        for rules in (
            "mode * shield\nssh claude devbox.tail-test.ts.net 100.64.0.9\ndeny claude devbox.tail-test.ts.net\n",
            "mode * strict\ndeny * 100.64.0.9\nssh claude devbox.tail-test.ts.net 100.64.0.9\n",
        ):
            e = T.env(rules); srv.reset(); e.fresh()
            st, s = e.connect("devbox.tail-test.ts.net:22"); s.close()
            assert st == 403, (rules, st)
            e.log(app="claude", host="devbox.tail-test.ts.net", verdict="deny", reason=("rules-shield", "rules-strict"))
            assert srv.conns == 0
        # Offline refuses ssh.
        e_off = T.env("no-blocklist\nmode claude offline\nssh claude devbox.tail-test.ts.net 100.64.0.9\n")
        srv.reset(); e_off.fresh()
        st, s = e_off.connect("devbox.tail-test.ts.net:22"); s.close()
        assert st == 403
        e_off.log(app="claude", host="devbox.tail-test.ts.net", verdict="deny", reason="rules-offline")
        assert srv.conns == 0
        # Works in Shield, then removing the rule closes the way within 2s even with DNS cached.
        e = T.env("mode * shield\ndeny * tracker.bad.test\nssh claude devbox.tail-test.ts.net 100.64.0.9\n")
        st, out = ssh_exchange(e, "devbox.tail-test.ts.net:22")
        assert st == 200 and b"ECHO:" in out
        tmp = e.rules.with_suffix(".new"); tmp.write_text("mode * shield\ndeny * tracker.bad.test\n"); tmp.rename(e.rules)
        time.sleep(2)
        srv.reset(); e.fresh()
        st, s = e.connect("devbox.tail-test.ts.net:22"); s.close()
        assert st == 403, f"expected 403 after removing ssh rule, got {st}"
        e.log(app="claude", host="devbox.tail-test.ts.net", verdict="deny", reason=("private-address", "rules-shield"))
        assert srv.conns == 0
    finally:
        srv.close()


@test("core")
def test_ssh_protocol_enforcement_and_byte_relay(T):
    srv_pre = SshEchoServer("100.64.0.9", 22, banner=b"Welcome\r\nNotice\r\nSSH-2.0-Tailscale\r\n", client_first=False, split_at=22)
    srv_cf = SshEchoServer("100.64.0.10", 22, banner=b"SSH-1.99-OldSrv\r\n", client_first=True)
    srv_bad = SshEchoServer("192.168.1.9", 22, banner=b"HTTP/1.1 200 OK\r\n\r\n", client_first=True)
    try:
        rules = (
            "mode * shield\n"
            "deny * tracker.bad.test\n"
            "ssh claude 100.64.0.9\n"
            "ssh claude 100.64.0.10\n"
            "ssh claude 192.168.1.9\n"
        )
        e = T.env(rules)
        # Server-first with pre-banner lines + split server & client banners.
        st, out = ssh_exchange(e, "100.64.0.9:22", split_client=6)
        assert st == 200 and b"SSH-2.0-Tailscale\r\n" in out and b"ECHO:\x00\x01\xffPINGEND" in out, (st, out)
        # Client-first with SSH-1.99 and pipelined payload in same write as banner.
        st, s = e.connect("100.64.0.10:22"); assert st == 200
        s.settimeout(5); s.sendall(b"SSH-2.0-PipeCli\r\nPIPELINED_END")
        got = b""
        while b"ECHO:" not in got:
            d = s.recv(4096)
            if not d: break
            got += d
        s.close()
        assert b"SSH-1.99-OldSrv\r\n" in got and b"ECHO:PIPELINED_END" in got, got
        # Non-SSH client data: closed with bad-ssh, zero client bytes forwarded to server.
        for junk in (b"GET / HTTP/1.1\r\n\r\n", hello("devbox"), b"SSH-1.5-Old\r\n", b"SSH-2.0-" + b"a" * 250 + b"\r\n"):
            srv_cf.reset(); e.fresh()
            st, s = e.connect("100.64.0.10:22"); assert st == 200
            got = e.say(s, junk)
            assert got == b"", f"non-SSH client data was answered: {got!r}"
            e.log(app="claude", host="100.64.0.10", verdict="deny", reason="bad-ssh")
            assert srv_cf.wait_idle() and srv_cf.received == b"", f"client bytes leaked to server: {srv_cf.received!r}"
        # Non-SSH server: pipelined client payload after valid banner must NOT reach the bad server.
        srv_bad.reset(); e.fresh()
        st, s = e.connect("192.168.1.9:22"); assert st == 200
        got = e.say(s, b"SSH-2.0-GoodCli\r\nSECRET_AFTER_BANNER")
        assert got == b"", f"non-SSH server was answered: {got!r}"
        e.log(app="claude", host="192.168.1.9", verdict="deny", reason="bad-ssh")
        assert srv_bad.wait_idle() and b"SECRET_AFTER_BANNER" not in srv_bad.received, srv_bad.received
    finally:
        srv_pre.close(); srv_cf.close(); srv_bad.close()


@test("core")
def test_pinned_allow_five_field_rule(T):
    srv_other = Server("100.64.0.10", 4443)
    srv_alt = Server("100.64.0.9", 0)
    try:
        rules = (
            "mode * strict\n"
            "deny * tracker.bad.test\n"
            "allow claude devbox.tail-test.ts.net 100.64.0.9 4443\n"
            "allow claude moved.tail-test.ts.net 100.64.0.9 4443\n"
        )
        e = T.env(rules)
        T.tail.reset()
        st, r = e.fetch("devbox.tail-test.ts.net")
        assert st == 200 and r.startswith(b"got "), (st, r)
        assert T.tail.conns == 1
        refused(e, f"devbox.tail-test.ts.net:{srv_alt.port}", srv_alt, app="claude", reason=("rules-strict",))
        refused(e, "devbox.tail-test.ts.net:4443", T.tail, app="codex", reason=("rules-strict",))
        refused(e, "moved.tail-test.ts.net:4443", srv_other, app="claude", reason=("device-changed",))
        # In Shield mode too, a pinned name resolving to a public IP is refused with device-changed.
        e_sh = T.env("mode * shield\ndeny * tracker.bad.test\nallow claude moved-pub.tail-test.ts.net 100.64.0.9 4443\n")
        refused(e_sh, "moved-pub.tail-test.ts.net:4443", T.api, app="claude", reason=("device-changed",))
    finally:
        srv_other.close(); srv_alt.close()


@test("core")
def test_box_ssh_scp_git_and_host_keys(T):
    # Real OpenSSH sshd on 100.64.0.9:22, real ssh/scp/git inside the box.
    e = T.env("mode * shield\ndeny * tracker.bad.test\nssh claude devbox.tail-test.ts.net 100.64.0.9\nssh claude devbox 100.64.0.9\n")
    proj = e.dir / "proj"; proj.mkdir()
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    sdir = proj / "sshd"; sdir.mkdir()
    host_key = sdir / "host_ed25519"
    user_key = sdir / "user_ed25519"
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True)
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(user_key)], check=True)
    auth_keys = sdir / "authorized_keys"
    auth_keys.write_text((user_key.with_suffix(".pub")).read_text())
    auth_keys.chmod(0o600); user_key.chmod(0o600)
    known = sdir / "known_hosts"
    pub = host_key.with_suffix(".pub").read_text().strip()
    known.write_text(f"devbox {pub}\ndevbox.tail-test.ts.net {pub}\n")
    Sshd(e, "100.64.0.9", f"HostKey={host_key}", f"AuthorizedKeysFile={auth_keys}", "StrictModes=no", "UsePAM=no",
         "PasswordAuthentication=no", "KbdInteractiveAuthentication=no", "Subsystem=sftp /usr/lib/ssh/sftp-server")
    ssh_opts = ["-i", str(user_key), "-o", f"UserKnownHostsFile={known}", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes"]
    # 1. Plain ssh inside the box (no -F /dev/null, no -o ProxyCommand).
    r = e.cli("run", "claude", "/usr/bin/ssh", *ssh_opts, "devbox", "echo", "SSH_BOX_OK")
    assert r.returncode == 0 and "SSH_BOX_OK" in r.stdout and "Bad owner or permissions" not in r.stderr, (r.returncode, r.stdout, r.stderr)
    # 2. Host key checking stays on: unknown host key is refused in batch mode.
    r_hk = e.cli("run", "claude", "/usr/bin/ssh", "-i", str(user_key), "-o", "UserKnownHostsFile=/dev/null", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "devbox", "echo", "NO")
    assert r_hk.returncode != 0 and "NO" not in r_hk.stdout and ("host key" in r_hk.stderr.lower() or "verification failed" in r_hk.stderr.lower()), (r_hk.returncode, r_hk.stdout, r_hk.stderr)
    # 3. Plain scp inside the box.
    src_f = proj / "upload.txt"; dst_f = e.dir / "uploaded.txt"
    src_f.write_text("scp payload 5a\n")
    r_scp = e.cli("run", "claude", "/usr/bin/scp", "-O", *ssh_opts, str(src_f), f"devbox:{dst_f}")
    assert r_scp.returncode == 0 and dst_f.read_text() == "scp payload 5a\n", (r_scp.returncode, r_scp.stdout, r_scp.stderr)
    # 4. Git over SSH inside the box.
    repo = e.dir / "origin.git"; work_src = e.dir / "work_src"; cloned = proj / "cloned"
    subprocess.run(["/usr/bin/git", "init", "--bare", "-b", "main", "-q", str(repo)], check=True)
    subprocess.run(["/usr/bin/git", "init", "-q", str(work_src)], check=True)
    (work_src / "hi.txt").write_text("hello git ssh\n")
    git_env = {**e.env, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["/usr/bin/git", "-C", str(work_src), "add", "hi.txt"], env=git_env, check=True)
    subprocess.run(["/usr/bin/git", "-C", str(work_src), "commit", "-q", "-m", "init"], env=git_env, check=True)
    subprocess.run(["/usr/bin/git", "-C", str(work_src), "push", "-q", str(repo), "HEAD:refs/heads/main"], env=git_env, check=True)
    git_ssh = f"/usr/bin/ssh -i {user_key} -o UserKnownHostsFile={known} -o StrictHostKeyChecking=yes -o BatchMode=yes"
    r_git = e.cli("run", "claude", "/usr/bin/env", f"GIT_SSH_COMMAND={git_ssh}", "/usr/bin/git", "clone", "-q", f"ssh://devbox{repo}", str(cloned))
    assert r_git.returncode == 0 and (cloned / "hi.txt").read_text() == "hello git ssh\n", (r_git.returncode, r_git.stdout, r_git.stderr)
    # 5. Unapproved device fails quickly with firewall name and approval command.
    t0 = time.time()
    r_no = e.cli("run", "claude", "/usr/bin/ssh", *ssh_opts, "otherbox.tail-test.ts.net", "echo", "NO")
    dt = time.time() - t0
    assert r_no.returncode != 0 and dt < 5.0, (r_no.returncode, dt, r_no.stderr)
    assert "BloodBox > Tailscale" in r_no.stderr and "access for claude" in r_no.stderr, r_no.stderr
    assert "BloodBox" in r_no.stderr and "bloodfw allow-device claude otherbox.tail-test.ts.net" in r_no.stderr, r_no.stderr


@test("core")
def test_devices_cli_allow_remove_and_concurrency(T):
    e = T.env(start=False); works(e)
    fake_ts = e.dir / "fake-tailscale"
    ts_json = json.dumps({
        "Self": {
            "HostName": "workstation", "DNSName": "workstation.tail-test.ts.net.",
            "TailscaleIPs": ["100.64.0.1"], "Online": True,
            "PublicKey": "nodekey:SECRET_SELF_KEY", "UserID": 777777,
        },
        "Peer": {
            "nodekey:SECRET_PEER_1": {
                "HostName": "devbox", "DNSName": "devbox.tail-test.ts.net.",
                "TailscaleIPs": ["100.64.0.9", "fd7a:115c:a1e0::9"], "Online": True,
                "PublicKey": "nodekey:SECRET_PEER_1",
            },
            "nodekey:SECRET_PEER_2": {
                "HostName": "otherbox", "DNSName": "otherbox.tail-test.ts.net.",
                "TailscaleIPs": ["100.64.0.10"], "Online": False,
            },
            "nodekey:SECRET_DUP_1": {
                "HostName": "dup", "DNSName": "dup-a.tail-test.ts.net.",
                "TailscaleIPs": ["100.64.0.11"], "Online": True,
            },
            "nodekey:SECRET_DUP_2": {
                "HostName": "dup", "DNSName": "dup-b.tail-test.ts.net.",
                "TailscaleIPs": ["100.64.0.12"], "Online": True,
            },
        },
        "User": {"777777": {"LoginName": "private@example.invalid", "DisplayName": "Private Person"}},
    })
    fake_ts.write_text(f"#!/bin/sh\ncat <<'EOF'\n{ts_json}\nEOF\n")
    fake_ts.chmod(0o755)
    # 1. Missing tailscale gives clear message and non-zero exit.
    r_miss = e.cli("devices", BLOODFW_TAILSCALE_BIN="/nonexistent/tailscale")
    assert r_miss.returncode != 0 and "tailscale" in (r_miss.stdout + r_miss.stderr).lower(), r_miss
    # 2. `bloodfw devices` lists devices without leaking keys, emails or user IDs.
    r_dev = e.cli("devices", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_dev.returncode == 0, r_dev
    for want in ("devbox", "100.64.0.9", "online", "otherbox", "100.64.0.10", "offline"):
        assert want in r_dev.stdout, (want, r_dev.stdout)
    for secret in ("SECRET_SELF_KEY", "SECRET_PEER_1", "private@example.invalid", "Private Person", "777777"):
        assert secret not in r_dev.stdout and secret not in r_dev.stderr, (secret, r_dev.stdout)
    # 3. `allow-device` writes rules, prints plain warning (without claiming a key is needed), and is idempotent.
    r_add = e.cli("allow-device", "claude", "DEVBOX", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_add.returncode == 0, r_add
    assert "run commands on that device with your login" in r_add.stdout and "cannot see inside SSH" in r_add.stdout, r_add.stdout
    assert "key" not in r_add.stdout.lower(), r_add.stdout
    assert "no matching SSH host keys" in r_add.stderr, r_add.stderr
    t1 = e.rules.read_text()
    assert t1.count("device claude devbox.tail-test.ts.net 100.64.0.9\n") == 1, t1
    ino1 = e.rules.stat().st_ino
    r_add2 = e.cli("allow-device", "claude", "devbox.tail-test.ts.net.", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_add2.returncode == 0 and e.rules.read_text() == t1 and e.rules.stat().st_ino == ino1, (r_add2, e.rules.read_text())
    r_dev2 = e.cli("devices", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert any("devbox" in l and "claude" in l for l in r_dev2.stdout.splitlines()), r_dev2.stdout
    # 4. Unknown app, unknown device, and ambiguous device refuse without modifying the file byte-for-byte.
    for cmd in (
        ("allow-device", "claud", "devbox"),
        ("allow-device", "claude", "ghost"),
        ("allow-device", "claude", "dup"),
        ("remove-device", "claud", "devbox"),
        ("remove-device", "claude", "ghost"),
        ("remove-device", "claude", "dup"),
    ):
        r_bad = e.cli(*cmd, BLOODFW_TAILSCALE_BIN=str(fake_ts))
        assert r_bad.returncode in (1, 2) and e.rules.read_bytes() == t1.encode(), (cmd, r_bad)
    # 5. `remove-device` takes it away and doing it twice changes nothing.
    r_rm = e.cli("remove-device", "claude", "100.64.0.9", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_rm.returncode == 0 and "devbox" not in e.rules.read_text(), (r_rm, e.rules.read_text())
    t2 = e.rules.read_bytes(); ino2 = e.rules.stat().st_ino
    r_rm2 = e.cli("remove-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_rm2.returncode == 0 and e.rules.read_bytes() == t2 and e.rules.stat().st_ino == ino2, r_rm2
    # 6. Concurrent allow-device and mode saves do not lose updates.
    env_ts = {**e.env, "BLOODFW_TAILSCALE_BIN": str(fake_ts)}
    p1 = subprocess.Popen([f"{e.bin}/bloodfw", "allow-device", "claude", "devbox"], env=env_ts, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([f"{e.bin}/bloodfw", "allow-device", "codex", "otherbox"], env=env_ts, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    o1, e1 = p1.communicate(timeout=15); o2, e2 = p2.communicate(timeout=15)
    text = e.rules.read_text()
    assert "deny * tracker.bad.test" in text, text
    if p1.returncode == 0 and p2.returncode == 0:
        assert "device claude devbox.tail-test.ts.net 100.64.0.9" in text and "device codex otherbox.tail-test.ts.net 100.64.0.10" in text, text
    else:
        assert (p1.returncode == 0) != (p2.returncode == 0), (p1.returncode, p2.returncode, o1, e1, o2, e2)
        assert "conflict" in (o1 + e1 + o2 + e2).lower(), (o1, e1, o2, e2)


@test("core")
def test_box_has_no_tailscale_socket_and_commands_refuse_in_box(T):
    e = T.env()
    # Create a stand-in tailscaled.sock in /run/tailscale outside the box.
    ts_sock = pathlib.Path("/run/tailscale/tailscaled.sock")
    s = socket.socket(socket.AF_UNIX); s.bind(str(ts_sock)); s.listen(2)
    try:
        # Inside the box, /run/tailscale/tailscaled.sock must not be reachable.
        r_sock = e.boxed("import os, socket\nprint(os.path.exists('/run/tailscale/tailscaled.sock'))\ns=socket.socket(socket.AF_UNIX)\ntry:\n s.connect('/run/tailscale/tailscaled.sock'); print('OPEN')\nexcept OSError:\n print('closed')")
        assert r_sock.stdout.splitlines() == ["False", "closed"], (r_sock.stdout, r_sock.stderr)
        # All three commands (plus mode and project commands) refuse inside the box, even if env vars are cleared!
        for sub in (("devices",), ("allow-device", "claude", "devbox"), ("remove-device", "claude", "devbox"), ("mode", "claude", "off"), ("projects",), ("allow-project", "claude", "/tmp"), ("remove-project", "claude", "/tmp"), ("box-setup", "claude")):
            r1 = e.cli("run", "claude", f"{e.bin}/bloodfw", *sub)
            explained(r1, "box")
            r2 = e.cli("run", "claude", "/usr/bin/env", "-i", "PATH=/opt/bloodfw:/usr/bin", f"HOME={e.home}", "/opt/bloodfw/bloodfw", *sub)
            explained(r2, "box")
    finally:
        s.close()
        if ts_sock.exists(): ts_sock.unlink()


@test("core")
def test_broad_private_warning_suggests_canonical_rule(T):
    e = T.env("no-blocklist\nmode * shield\nallow claude 127.1\n")
    r = e.cli("status")
    assert r.returncode == 0 and "allow claude 127.0.0.1 443" in r.stdout, r.stdout


@test("core")
def test_allow_device_opens_ip_and_ssh_config_alias(T):
    e = T.env("mode * shield\ndeny * tracker.bad.test\n")
    fake_ts = e.dir / "fake-ts"
    fake_ts.write_text('#!/bin/sh\necho \'{"Peer":{"k1":{"HostName":"devbox","DNSName":"devbox.tail-test.ts.net.","TailscaleIPs":["100.64.0.9","fd7a:115c:a1e0::9"],"Online":true}}}\'\n')
    fake_ts.chmod(0o755)
    # A file with hand-written name lines: allow-device adds its one device line and leaves theirs alone.
    old_rules = "mode * shield\ndeny * tracker.bad.test\nssh claude devbox.tail-test.ts.net 100.64.0.9\nssh claude devbox 100.64.0.9\n"
    e.rules.write_text(old_rules)
    r_up = e.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_up.returncode == 0, r_up
    t_up = e.rules.read_text()
    assert t_up == old_rules + "device claude devbox.tail-test.ts.net 100.64.0.9\n", t_up
    ino_up = e.rules.stat().st_ino
    r_up2 = e.cli("allow-device", "claude", "100.64.0.9", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_up2.returncode == 0 and e.rules.read_text() == t_up and e.rules.stat().st_ino == ino_up, r_up2
    # Removing cannot close what their own lines open, and must say so.
    r_kept = e.cli("remove-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_kept.returncode != 0 and "ssh claude devbox 100.64.0.9" in r_kept.stdout and "Removed" not in r_kept.stdout, r_kept
    assert e.rules.read_text() == old_rules, e.rules.read_text()
    # From a clean file, the one device line is enough for every way of naming the device.
    e.rules.write_text("mode * shield\ndeny * tracker.bad.test\n")
    assert e.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    time.sleep(2)
    # Start real sshd on 100.64.0.9:22 and test real ssh by short name, full name, bare IP, and ~/.ssh/config alias.
    proj = e.dir / "proj"; proj.mkdir()
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    sdir = proj / "sshd"; sdir.mkdir()
    host_key = sdir / "host_ed25519"; user_key = sdir / "user_ed25519"
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True)
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(user_key)], check=True)
    auth_keys = sdir / "authorized_keys"; auth_keys.write_text(user_key.with_suffix(".pub").read_text())
    auth_keys.chmod(0o600); user_key.chmod(0o600)
    known = sdir / "known_hosts"; pub = host_key.with_suffix(".pub").read_text().strip()
    known.write_text(f"devbox {pub}\ndevbox.tail-test.ts.net {pub}\n100.64.0.9 {pub}\n")
    priv_ssh = e.home / ".local/share/bloodfw/homes/claude/.ssh"; priv_ssh.mkdir(parents=True, mode=0o700)
    (priv_ssh / "config").write_text("Host myalias\n  HostName 100.64.0.9\n")
    (priv_ssh / "config").chmod(0o600)
    Sshd(e, "100.64.0.9", f"HostKey={host_key}", f"AuthorizedKeysFile={auth_keys}", "StrictModes=no", "UsePAM=no",
         "PasswordAuthentication=no", "KbdInteractiveAuthentication=no")
    ssh_opts = ["-i", str(user_key), "-o", f"UserKnownHostsFile={known}", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes"]
    for target in ("devbox", "devbox.tail-test.ts.net", "100.64.0.9", "myalias"):
        r = e.cli("run", "claude", "/usr/bin/ssh", *ssh_opts, target, "echo", f"OK_{target}")
        assert r.returncode == 0 and f"OK_{target}" in r.stdout, (target, r.returncode, r.stdout, r.stderr)
    # No injected known_hosts or private alias. Use the host's public records.
    source = e.home / ".ssh"; source.mkdir(mode=0o700)
    (source / "config").write_text(
        "Host laptop\n HostName devbox.tail-test.ts.net\n User testuser\n Port 22\n"
        " IdentityFile /hidden\n ProxyCommand false\n ForwardAgent yes\n LocalForward 8000 bad:80\n"
        "Host other\n HostName hidden.example\nHost *\n User hidden\n")
    keys = source / "known_hosts"
    keys.write_text(f"devbox.tail-test.ts.net,hidden.example {pub} hidden\nhidden {pub}\n")
    cache = e.home / ".local/share/bloodfw/ssh/claude/known_hosts"
    assert e.cli("box-setup", "claude", input="n\nn\n").returncode == 0
    assert cache.is_file() and "hidden" not in cache.read_text()
    cache.write_text("")
    assert e.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    assert "ssh-ed25519" in cache.read_text()
    inspect = """from pathlib import Path
for name in ('ssh_config', 'ssh_known_hosts'):
    path = Path('/etc/ssh') / name
    print(path.read_text())
    try: path.open('a')
    except OSError: pass
    else: raise AssertionError('writable SSH settings')"""
    got = e.boxed(inspect)
    assert got.returncode == 0 and "Host laptop" in got.stdout and "hidden" not in got.stdout, got
    assert "ForwardAgent yes" not in got.stdout and "ProxyCommand false" not in got.stdout and "LocalForward" not in got.stdout
    other = e.boxed(inspect, app="codex")
    assert other.returncode == 0 and "laptop" not in other.stdout and "ssh-ed25519" not in other.stdout, other
    def login(target):
        return e.cli("run", "claude", "/usr/bin/ssh", "-i", str(user_key), "-o", "BatchMode=yes", target, "true")
    for target in ("laptop", "devbox.tail-test.ts.net"):
        r = login(target)
        assert r.returncode == 0, r
    trusted = keys.read_text()
    keys.write_text(trusted + f"@revoked devbox.tail-test.ts.net {pub}\n")
    revoked = login("laptop")
    assert revoked.returncode != 0 and "REVOKED" in revoked.stderr, revoked
    keys.write_text("devbox.tail-test.ts.net " + user_key.with_suffix(".pub").read_text())
    changed = login("laptop")
    assert changed.returncode != 0 and "HOST IDENTIFICATION HAS CHANGED" in changed.stderr, changed
    keys.write_text(trusted)
    keys.rename(source / "outside")
    keys.symlink_to(source / "outside")
    assert login("laptop").returncode != 0
    keys.unlink()
    (source / "outside").rename(keys)
    # remove-device takes away the one device line.
    r_rm = e.cli("remove-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_rm.returncode == 0, r_rm
    assert cache.read_text() == ""
    after = e.boxed(inspect)
    assert after.returncode == 0 and "laptop" not in after.stdout and "ssh-ed25519" not in after.stdout, after
    time.sleep(1.5)
    denied = e.cli("run", "claude", "/usr/bin/ssh", *ssh_opts, "devbox.tail-test.ts.net", "true")
    assert denied.returncode != 0, denied
    t_after = e.rules.read_text()
    assert "devbox" not in t_after and "100.64.0.9" not in t_after, t_after


@test("core")
def test_allow_device_replaces_old_pin_on_ip_change(T):
    e = T.env("mode * shield\ndeny * tracker.bad.test\n", start=False)
    fake_ts = e.dir / "fake-ts"
    def set_ts(dev_ip):
        data = {"Peer": {
            "k1": {"HostName": "devbox", "DNSName": "devbox.tail-test.ts.net.", "TailscaleIPs": [dev_ip], "Online": True},
            "k2": {"HostName": "otherbox", "DNSName": "otherbox.tail-test.ts.net.", "TailscaleIPs": ["100.64.0.10"], "Online": True},
        }}
        fake_ts.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(data)}\nEOF\n")
        fake_ts.chmod(0o755)
    set_ts("100.64.0.9")
    assert e.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    assert e.cli("allow-device", "codex", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    assert e.cli("allow-device", "claude", "otherbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    # Device gets a new IP: re-approving for claude must replace claude's old pins and say old -> new.
    set_ts("100.64.0.99")
    r = e.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r.returncode == 0, r
    assert "100.64.0.9" in r.stdout and "100.64.0.99" in r.stdout and "changed" in r.stdout.lower(), r.stdout
    t = e.rules.read_text()
    assert "device claude devbox.tail-test.ts.net 100.64.0.9\n" not in t, t
    assert t.count("device claude devbox.tail-test.ts.net 100.64.0.99\n") == 1, t
    # Other app and other device pins stay untouched.
    assert "device codex devbox.tail-test.ts.net 100.64.0.9\n" in t, t
    assert "device claude otherbox.tail-test.ts.net 100.64.0.10\n" in t, t


@test("core")
def test_box_starts_without_openssh_and_still_detects_box(T):
    e = T.env()
    assert not pathlib.Path("/etc/ssh/ssh_config").exists(), "control failed: /etc/ssh/ssh_config should be absent"
    r = e.cli("run", "claude", "echo", "BOX_NO_SSH_OK")
    assert r.returncode == 0 and "BOX_NO_SSH_OK" in r.stdout, (r.returncode, r.stdout, r.stderr)
    # Even with env -i and no /etc/ssh/ssh_config, all three commands still refuse inside the box.
    for sub in (("devices",), ("allow-device", "claude", "devbox"), ("remove-device", "claude", "devbox")):
        r_ref = e.cli("run", "claude", "/usr/bin/env", "-i", "PATH=/opt/bloodfw:/usr/bin", f"HOME={e.home}", "/opt/bloodfw/bloodfw", *sub)
        explained(r_ref, "box")


@test("core")
def test_devices_reports_broken_and_missing_rules(T):
    e = T.env(start=False)
    fake_ts = e.dir / "fake-ts"
    fake_ts.write_text('#!/bin/sh\necho \'{"Peer":{"k1":{"HostName":"devbox","DNSName":"devbox.tail-test.ts.net.","TailscaleIPs":["100.64.0.9"],"Online":true}}}\'\n')
    fake_ts.chmod(0o755)
    # Broken rules file: still lists devices, shows agents: unknown (not none), prints rules error, exits non-zero.
    e.rules.write_text("bogus line\n")
    r_bad = e.cli("devices", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_bad.returncode != 0, r_bad
    assert "devbox" in r_bad.stdout and "100.64.0.9" in r_bad.stdout, r_bad.stdout
    assert "agents: unknown" in r_bad.stdout and "agents: none" not in r_bad.stdout, r_bad.stdout
    assert "rules" in (r_bad.stdout + r_bad.stderr).lower(), (r_bad.stdout, r_bad.stderr)
    # Missing rules file: same.
    e.rules.unlink()
    r_miss = e.cli("devices", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r_miss.returncode != 0, r_miss
    assert "devbox" in r_miss.stdout and "agents: unknown" in r_miss.stdout and "agents: none" not in r_miss.stdout, r_miss.stdout
    assert "missing" in (r_miss.stdout + r_miss.stderr).lower(), (r_miss.stdout, r_miss.stderr)


@test("core")
def test_ssh_refusal_messages_cover_all_causes(T):
    e = T.env("mode * strict\ndeny * tracker.bad.test\nssh claude moved.tail-test.ts.net 100.64.0.9\n")
    # 1. Unapproved public host in Strict: covers Tailscale command, rules file line, home network form, and running outside the box.
    r_pub = e.cli("run", "claude", "/usr/bin/ssh", "-o", "BatchMode=yes", "gitpub.good.test", "echo", "NO")
    assert r_pub.returncode != 0, r_pub
    err = r_pub.stderr
    assert "BloodBox" in err and "outside the box" in err.lower(), err
    assert "bloodfw allow-device claude gitpub.good.test" in err, err
    assert "ssh claude gitpub.good.test" in err and "<ip>" in err.lower(), err
    # 2. Pinned device whose IP changed: tells the user the address no longer matches and to run outside the box.
    r_chg = e.cli("run", "claude", "/usr/bin/ssh", "-o", "BatchMode=yes", "moved.tail-test.ts.net", "echo", "NO")
    assert r_chg.returncode != 0, r_chg
    err2 = r_chg.stderr
    assert "device-changed" in err2 and "outside the box" in err2.lower(), err2
    assert "address no longer matches" in err2.lower(), err2


# ---------- step 5a review blockers (Astra) ----------

@test("core")
def test_remove_moved_device_closes_old_ip(T):
    srv = SshEchoServer("100.64.0.9", 22)
    try:
        e = T.env("no-blocklist\nmode * strict\n", start=False)
        fake_ts = e.dir / "fake-ts"
        def set_peers(peers):
            data = {"Peer": {str(i): {"HostName": h, "DNSName": d, "TailscaleIPs": [ip], "Online": True} for i, (h, d, ip) in enumerate(peers)}}
            fake_ts.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(data)}\nEOF\n")
            fake_ts.chmod(0o755)
        set_peers([("devbox", "devbox.tail-test.ts.net.", "100.64.0.9")])
        r_add = e.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts))
        assert r_add.returncode == 0, r_add
        assert "device claude devbox.tail-test.ts.net 100.64.0.9\n" in e.rules.read_text(), e.rules.read_text()
        e.start(); assert e.up()
        st, out = ssh_exchange(e, "100.64.0.9:22"); assert st == 200 and b"ECHO:" in out, (st, out)
        # Device moves to .10 and .9 now belongs to another device; removing devbox must close .9 within 2s.
        set_peers([("devbox", "devbox.tail-test.ts.net.", "100.64.0.10"), ("replacement", "replacement.tail-test.ts.net.", "100.64.0.9")])
        r_rm = e.cli("remove-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts))
        assert r_rm.returncode == 0, r_rm
        assert "100.64.0.9" not in e.rules.read_text(), e.rules.read_text()
        time.sleep(2)
        st2, _ = ssh_exchange(e, "100.64.0.9:22"); assert st2 == 403, f"old bare IP stayed open: got {st2}"
        # Removing a device that Tailscale no longer lists works by saved full name or saved IP.
        set_peers([("devbox", "devbox.tail-test.ts.net.", "100.64.0.9")])
        assert e.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
        set_peers([])
        r_gone = e.cli("remove-device", "claude", "devbox.tail-test.ts.net", BLOODFW_TAILSCALE_BIN=str(fake_ts))
        assert r_gone.returncode == 0 and "devbox.tail-test.ts.net" not in e.rules.read_text(), (r_gone, e.rules.read_text())
        # If another rule still leaves the device open after removal, warn plainly and exit non-zero.
        e2 = T.env("no-blocklist\nmode * shield\nallow claude 100.64.0.9 22\n", start=False)
        set_peers([("devbox", "devbox.tail-test.ts.net.", "100.64.0.9")])
        assert e2.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
        r_still = e2.cli("remove-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts))
        assert r_still.returncode != 0 and "allow claude 100.64.0.9 22" in (r_still.stdout + r_still.stderr), r_still
        assert "allow claude 100.64.0.9 22" in e2.rules.read_text()
    finally:
        srv.close()


@test("core")
def test_device_edits_preserve_shared_short_names_and_manual_rules(T):
    e = T.env("no-blocklist\nmode * strict\n", start=False)
    fake_ts = e.dir / "fake-ts"
    def set_peers(peers):
        data = {"Peer": {str(i): {"HostName": h, "DNSName": d, "TailscaleIPs": [ip], "Online": True} for i, (h, d, ip) in enumerate(peers)}}
        fake_ts.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(data)}\nEOF\n")
        fake_ts.chmod(0o755)
    # 1. Two devices sharing short name `dup`: approving both and removing one keeps the other intact.
    set_peers([("dup", "dup.one.ts.net.", "100.64.0.9"), ("dup", "dup.two.ts.net.", "100.64.0.10")])
    assert e.cli("allow-device", "claude", "dup.one.ts.net", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    assert e.cli("allow-device", "claude", "dup.two.ts.net", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    t_both = e.rules.read_text()
    assert "device claude dup.one.ts.net 100.64.0.9\n" in t_both and "device claude dup.two.ts.net 100.64.0.10\n" in t_both, ("approving one device rewrote another", t_both)
    assert e.cli("remove-device", "claude", "dup.one.ts.net", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    t_one = e.rules.read_text()
    assert "dup.one.ts.net" not in t_one and "device claude dup.two.ts.net 100.64.0.10\n" in t_one, ("wrong lines after removing dup.one", t_one)
    # 2. Device whose HostName is github.com next to hand-written `ssh claude github.com`: never touch manual lines.
    e2 = T.env("no-blocklist\nmode * strict\nssh claude github.com\n", start=False)
    set_peers([("github.com", "devbox.tail-test.ts.net.", "100.64.0.9")])
    assert e2.cli("allow-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    assert e2.cli("remove-device", "claude", "devbox", BLOODFW_TAILSCALE_BIN=str(fake_ts)).returncode == 0
    assert "ssh claude github.com\n" in e2.rules.read_text(), e2.rules.read_text()


@test("core")
def test_pinned_dns_lookup_bypasses_cache(T):
    srv_a = SshEchoServer("100.64.0.9", 22)
    srv_b = SshEchoServer("100.64.0.10", 22)
    try:
        e = T.env("no-blocklist\nmode * strict\ndevice claude devbox.tail-test.ts.net 100.64.0.9\n")
        st1, out1 = ssh_exchange(e, "devbox:22")
        assert st1 == 200 and b"ECHO:" in out1 and srv_a.conns == 1, (st1, out1, srv_a.conns)
        # Move devbox in /etc/hosts from .9 to .10 while within the 60s DNS cache TTL.
        hosts = pathlib.Path("/etc/hosts")
        hosts.write_text(hosts.read_text().replace("100.64.0.9 devbox\n", "100.64.0.10 devbox\n"))
        e.fresh()
        st2, _ = ssh_exchange(e, "devbox:22")
        assert st2 == 403, f"stale DNS cache allowed moved device: expected 403, got {st2}"
        e.log(app="claude", host="devbox", verdict="deny", reason="device-changed")
        assert srv_a.conns == 1 and srv_b.conns == 0, (srv_a.conns, srv_b.conns)
        # Update rules to new pin .10 -> must work at once after reload without stale cache.
        tmp = e.rules.with_suffix(".new"); tmp.write_text("no-blocklist\nmode * strict\ndevice claude devbox.tail-test.ts.net 100.64.0.10\n"); tmp.rename(e.rules)
        time.sleep(2)
        st3, out3 = ssh_exchange(e, "devbox:22")
        assert st3 == 200 and b"ECHO:" in out3 and srv_b.conns == 1, (st3, out3, srv_b.conns)
    finally:
        srv_a.close(); srv_b.close()


@test("core")
def test_reserved_ipv6_and_ipv4_special_ranges_refused(T):
    srv6 = SshEchoServer("4000::1", 22)
    srv_doc = SshEchoServer("2001:db8::1", 22)
    srv_b4 = SshEchoServer("198.18.0.1", 22)
    srv_pub6 = SshEchoServer("2606:4700::1", 22)
    try:
        # Public-only ssh rules must refuse reserved IPv6 and special IPv4 answers.
        e = T.env("no-blocklist\nmode * strict\nssh claude reserved6.good.test\nssh claude doc6.good.test\nssh claude bench4.good.test\nssh claude pub6.good.test\n")
        for host, srv in (("reserved6.good.test", srv6), ("doc6.good.test", srv_doc), ("bench4.good.test", srv_b4)):
            srv.reset(); e.fresh()
            st, s = e.connect(f"{host}:22"); s.close()
            assert st == 403, f"{host}: expected 403, got {st}"
            assert srv.conns == 0, f"{host}: server was contacted"
        # Ordinary public IPv6 still works.
        st_ok, out_ok = ssh_exchange(e, "pub6.good.test:22")
        assert st_ok == 200 and b"ECHO:" in out_ok, (st_ok, out_ok)
        # Bare/pinned rules with reserved IPv6 or special IPv4 must be rejected at parse time.
        for bad in ("4000::1", "2001:db8::1", "2001::1", "2002::1", "3fff::1", "64:ff9b::1.2.3.4", "::1.2.3.4",
                    "192.0.0.1", "192.0.2.1", "198.18.0.1", "198.51.100.1", "203.0.113.1"):
            eb = T.env(f"no-blocklist\nmode * strict\nssh claude {bad}\n", start=False); eb.start()
            code = eb.gate.wait(5)
            assert 0 < code < 126, (bad, code)
    finally:
        srv6.close(); srv_doc.close(); srv_b4.close(); srv_pub6.close()


@test("core")
def test_box_ssh_preserves_system_trust_and_revoked_keys(T):
    e = T.env("mode * shield\ndeny * tracker.bad.test\ndevice claude devbox.tail-test.ts.net 100.64.0.9\n")
    proj = e.dir / "proj"; proj.mkdir()
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    sdir = proj / "sshd"; sdir.mkdir()
    host_key = sdir / "host_ed25519"; user_key = sdir / "user_ed25519"
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True)
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(user_key)], check=True)
    auth_keys = sdir / "authorized_keys"; auth_keys.write_text(user_key.with_suffix(".pub").read_text())
    auth_keys.chmod(0o600); user_key.chmod(0o600)
    pub = host_key.with_suffix(".pub").read_text().strip()
    Sshd(e, "100.64.0.9", f"HostKey={host_key}", f"AuthorizedKeysFile={auth_keys}", "StrictModes=no", "UsePAM=no",
         "PasswordAuthentication=no", "KbdInteractiveAuthentication=no")
    # 1. Revoked host key in system-selected UserKnownHostsFile (/w/t1/proj/custom_known_hosts) MUST be refused inside the box even if ~/.ssh/known_hosts trusts it.
    (e.home / ".ssh").mkdir(mode=0o700)
    (e.home / ".ssh/known_hosts").write_text(f"devbox {pub}\n")
    priv_ssh = e.home / ".local/share/bloodfw/homes/claude/.ssh"; priv_ssh.mkdir(parents=True, mode=0o700)
    (priv_ssh / "known_hosts").write_text(f"devbox {pub}\n")
    kh = proj / "custom_known_hosts"
    kh.write_text(f"@revoked devbox {pub}\n")
    ssh_cmd = ["/usr/bin/ssh", "-i", str(user_key), "-o", "BatchMode=yes", "devbox", "echo", "YES"]
    r_out = subprocess.run(ssh_cmd, env=e.env, text=True, capture_output=True, timeout=6)
    r_in = e.cli("run", "claude", *ssh_cmd)
    assert r_out.returncode != 0 and "REVOKED" in r_out.stderr, (r_out.returncode, r_out.stderr)
    assert r_in.returncode != 0 and "YES" not in r_in.stdout and "REVOKED" in r_in.stderr, ("the box did not refuse the revoked key", r_in.returncode, r_in.stdout, r_in.stderr)
    # 2. Approved key only in system-selected trust file works inside the box too.
    kh.write_text(f"devbox {pub}\n")
    r_ok = e.cli("run", "claude", *ssh_cmd)
    assert r_ok.returncode == 0 and "YES" in r_ok.stdout, (r_ok.returncode, r_ok.stdout, r_ok.stderr)
    # 3. `ssh -G` outside vs inside the box: only proxy settings may differ.
    (e.home / ".ssh/config").write_text("Host mine\n  HostName devbox\n  User demo\n  ServerAliveInterval 44\n")
    (e.home / ".ssh/config").chmod(0o600)
    (priv_ssh / "config").write_text("Host mine\n  HostName devbox\n  User demo\n  ServerAliveInterval 44\n")
    (priv_ssh / "config").chmod(0o600)
    g_out = subprocess.run(["/usr/bin/ssh", "-G", "mine"], env=e.env, text=True, capture_output=True, check=True).stdout.splitlines()
    g_in = e.cli("run", "claude", "/usr/bin/ssh", "-G", "mine")
    assert g_in.returncode == 0, g_in
    g_box = g_in.stdout.splitlines()
    diff = [l for l in g_out if l not in g_box] + [l for l in g_box if l not in g_out]
    assert diff and all(l.split()[0] in ("proxycommand", "proxyjump", "proxyusefdpass") for l in diff), diff
    # 4. An included file that cannot be read turns SSH off in the box rather than dropping its restrictions.
    bad_inc = pathlib.Path("/etc/ssh/ssh_config.d/99-secret.conf")
    bad_inc.write_text("StrictHostKeyChecking yes\n"); bad_inc.chmod(0o000)
    try:
        r_unr = e.cli("run", "claude", *ssh_cmd)
        assert r_unr.returncode != 0 and "YES" not in r_unr.stdout, r_unr
        assert "SSH is turned off in this box" in r_unr.stderr and "99-secret.conf" in r_unr.stderr, r_unr.stderr
    finally:
        bad_inc.chmod(0o644); bad_inc.unlink()
    # 5. A file OpenSSH rejects only for its owner (root's files look like nobody's here) works through the copy.
    rooted = pathlib.Path("/usr/lib/systemd/ssh_config.d/20-systemd-ssh-proxy.conf")
    if not rooted.exists() or rooted.stat().st_uid == os.getuid(): raise Broken("no root-owned SSH config file to link to")
    link = pathlib.Path("/etc/ssh/ssh_config.d/30-rooted.conf"); link.symlink_to(rooted)
    try:
        r_bare = subprocess.run(["/usr/bin/ssh", "-G", "mine"], env=e.env, text=True, capture_output=True)
        assert r_bare.returncode != 0 and "Bad owner or permissions" in r_bare.stderr, (r_bare.returncode, r_bare.stderr)
        r_own = e.cli("run", "claude", *ssh_cmd)
        assert r_own.returncode == 0 and "YES" in r_own.stdout, (r_own.returncode, r_own.stdout, r_own.stderr)
    finally:
        link.unlink()


@test("core")
def test_half_close_preserves_replies_in_gate_door_and_helper(T):
    ls = listener("100.64.0.9", 22); ls.settimeout(6)
    try:
        e = T.env("no-blocklist\nmode * strict\nssh claude 100.64.0.9\n")
        cb, sb = b"SSH-2.0-cli\r\n", b"SSH-2.0-srv\r\n"
        def recv_exact(s, n):
            out = bytearray()
            while len(out) < n:
                d = s.recv(min(65536, n - len(out)))
                if not d: break
                out += d
            return bytes(out)
        # 1. Through gate directly: client half-close followed by 4 MB server reply, and server half-close followed by client send.
        big = pattern(4 * 1024 * 1024)
        st, c = e.connect("100.64.0.9:22"); assert st == 200
        u, _ = ls.accept(); c.settimeout(10); u.settimeout(10)
        c.sendall(cb); u.sendall(sb)
        assert recv_exact(u, len(cb)) == cb and recv_exact(c, len(sb)) == sb
        c.sendall(b"req"); c.shutdown(socket.SHUT_WR)
        assert recv_exact(u, 3) == b"req" and u.recv(1) == b""
        t = threading.Thread(target=lambda: (u.sendall(big), u.close()), daemon=True); t.start()
        got = recv_exact(c, len(big)); t.join(10); c.close()
        assert got == big, f"gate client half-close lost bytes: got {len(got)} of {len(big)}"
        # Server half-close through gate:
        st, c = e.connect("100.64.0.9:22"); assert st == 200
        u, _ = ls.accept(); c.settimeout(5); u.settimeout(5)
        c.sendall(cb); u.sendall(sb)
        assert recv_exact(u, len(cb)) == cb and recv_exact(c, len(sb)) == sb
        u.shutdown(socket.SHUT_WR); assert c.recv(1) == b""
        c.sendall(b"after"); c.shutdown(socket.SHUT_WR)
        assert recv_exact(u, 5) == b"after" and u.recv(1) == b""
        c.close(); u.close()
        # 2. Through door + --connect helper: client half-close with 4 MB reply, and server half-close.
        gate = f"{e.bin}/bloodfw-gate"
        door = subprocess.Popen([gate, "--door", "18080", e.sock("claude")], env=e.env); e.procs.append(door); time.sleep(0.15)
        q = subprocess.Popen([gate, "--connect", "100.64.0.9", "22"], env=e.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        e.procs.append(q); u, _ = ls.accept(); u.settimeout(10)
        q.stdin.write(cb); q.stdin.flush(); u.sendall(sb)
        assert recv_exact(u, len(cb)) == cb and q.stdout.read(len(sb)) == sb
        q.stdin.write(b"req"); q.stdin.close()
        assert recv_exact(u, 3) == b"req" and u.recv(1) == b""
        t = threading.Thread(target=lambda: (u.sendall(big), u.close()), daemon=True); t.start()
        got_h = q.stdout.read(); t.join(10)
        assert q.wait(timeout=5) == 0 and got_h == big, f"helper client half-close lost bytes: got {len(got_h)} of {len(big)}"
        # Server half-close through door + helper:
        q2 = subprocess.Popen([gate, "--connect", "100.64.0.9", "22"], env=e.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        e.procs.append(q2); u, _ = ls.accept(); u.settimeout(5)
        q2.stdin.write(cb); q2.stdin.flush(); u.sendall(sb)
        assert recv_exact(u, len(cb)) == cb and q2.stdout.read(len(sb)) == sb
        u.shutdown(socket.SHUT_WR); assert q2.stdout.read(1) == b""
        q2.stdin.write(b"after"); q2.stdin.close()
        assert recv_exact(u, 5) == b"after" and u.recv(1) == b""
        u.close(); assert q2.wait(timeout=5) == 0
        # A side that goes completely while the other is quiet leaves no descriptor behind.
        door.kill(); door.wait()
        fds = lambda: len(os.listdir(f"/proc/{e.gate.pid}/fd"))
        time.sleep(1.5); before = fds()
        for gone_late in (False, True):
            st, c = e.connect("100.64.0.9:22"); assert st == 200
            u, _ = ls.accept(); c.settimeout(5); u.settimeout(5)
            c.sendall(cb); u.sendall(sb)
            assert recv_exact(u, len(cb)) == cb and recv_exact(c, len(sb)) == sb
            if gone_late:
                c.shutdown(socket.SHUT_WR); assert u.recv(1) == b""; time.sleep(0.3)
            c.close(); time.sleep(2.5)
            assert fds() == before, (gone_late, before, fds())
            u.close()
    finally:
        ls.close()


@test("core")
def test_devices_lists_off_mode_and_allow_rules_accurately(T):
    e = T.env("no-blocklist\nmode * shield\nallow claude 100.64.0.9 22\nmode codex off\ndevice gemini devbox.tail-test.ts.net 100.64.0.9\n", start=False)
    fake_ts = e.dir / "fake-ts"
    fake_ts.write_text('#!/bin/sh\necho \'{"Peer":{"k1":{"HostName":"devbox","DNSName":"devbox.tail-test.ts.net.","TailscaleIPs":["100.64.0.9"],"Online":true}}}\'\n')
    fake_ts.chmod(0o755)
    r = e.cli("devices", BLOODFW_TAILSCALE_BIN=str(fake_ts))
    assert r.returncode == 0, r
    line = next((l for l in r.stdout.splitlines() if "devbox" in l), "")
    assert "agents: gemini" in line and "claude" in line and "codex" in line and "Off" in line, r.stdout


# ================= Part A: the gate and honest status (start of block) =================
def hs_hello(name, size=None, names=None):
    """The handshake message of a ClientHello. `size` pads it to exactly that many bytes."""
    def sni(ns):
        lst = b"".join(b"\0" + struct.pack(">H", len(n)) + n.encode() for n in ns)
        body = struct.pack(">H", len(lst)) + lst
        return struct.pack(">HH", 0, len(body)) + body
    ext = b"" if name is None else sni(names or [name])
    ext += struct.pack(">HH", 43, 3) + b"\x02\x03\x04"
    head = b"\x03\x03" + b"r" * 32 + b"\0" + struct.pack(">H", 2) + b"\x13\x01" + b"\x01\x00"
    if size is not None:
        pad = size - (4 + len(head) + 2 + len(ext) + 4)
        assert 0 <= pad <= 65535 - len(ext) - 4, pad
        ext += struct.pack(">HH", 21, pad) + b"\0" * pad
    b = head + struct.pack(">H", len(ext)) + ext
    return b"\x01" + struct.pack(">I", len(b))[1:] + b


def records(hs, each=16384):
    return b"".join(b"\x16\x03\x01" + struct.pack(">H", len(hs[i:i + each])) + hs[i:i + each] for i in range(0, len(hs), each))


def pieces(s, data, n):
    for i in range(0, len(data), n): s.sendall(data[i:i + n])


def closed_within(s, seconds):
    """True when the other side ends the connection within `seconds`; bytes it sends first are read away."""
    end = time.time() + seconds
    while True:
        left = end - time.time()
        if left <= 0: return False
        s.settimeout(left)
        try:
            if not s.recv(65536): return True
        except ConnectionError: return True
        except TimeoutError: return False


def state(e, app=None):
    return json.loads((e.run / "bloodfw" / (f"view/{app}/state.json" if app else "state.json")).read_text())


def until(what, ready, wait=5.0):
    end = time.time() + wait
    while True:
        try:
            got = ready()
            if got: return got
        except (OSError, ValueError, KeyError): pass
        if time.time() > end: raise AssertionError(f"not within {wait} s: {what}")
        time.sleep(0.05)


def gate_fds(e): return len(os.listdir(f"/proc/{e.gate.pid}/fd"))


def gate_kb(e): return int(re.search(r"VmRSS:\s+(\d+)", pathlib.Path(f"/proc/{e.gate.pid}/status").read_text()).group(1))


@test("core")
def test_internet_traffic_must_start_with_one_matching_tls_name(T):
    good = records(hs_hello("web.good.test"))
    cases = [
        (b"GET / HTTP/1.1\r\nHost: web.good.test\r\n\r\nEND", "not-tls"),
        (records(hs_hello(None)) + b"hiEND", "no-sni"),
        (records(hs_hello("tracker.bad.test")) + b"hiEND", "sni-mismatch"),
        (records(hs_hello("web.good.test", names=["web.good.test", "tracker.bad.test"])) + b"END", "bad-tls"),
        (records(hs_hello("web.good.test", names=["web.good.test", "web.good.test"])) + b"END", "bad-tls"),
        # A good name first, then a broken extension, or a second server_name extension.
        (records(hs_hello("web.good.test")[:-5] + b"\xff\xff\x02\x03\x04") + b"END", "bad-tls"),
        # A second message in the hello's own record.
        (records(hs_hello("web.good.test") + b"\x01\x00\x00\x00") + b"END", "bad-tls"),
        (good[:1] + b"\x02" + good[2:] + b"END", ("bad-tls", "not-tls")),
    ]
    for mode in ("shield", "strict"):
        e = T.env(f"mode * {mode}\nallow claude web.good.test\ndeny * tracker.bad.test\n")
        st, r = e.fetch("web.good.test"); assert st == 200 and r.startswith(b"got "), (mode, st, r)
        T.web.wait_idle()
        for data, reason in cases: cut(e, "web.good.test", T.web, data, reason)
        # A hello that stops half way, then the app hangs up: nothing reaches the server.
        T.web.reset(); e.fresh(); st, s = e.connect("web.good.test:4443"); assert st == 200
        s.sendall(good[:20]); s.close()
        e.log(host="web.good.test", verdict="deny", reason="bad-tls")
        assert T.web.wait_idle() and T.web.data == b""


@test("core")
def test_hello_in_pieces_and_records_up_to_the_limits(T):
    e = T.env()
    srv = T.web
    def send(data, size):
        srv.reset(); e.fresh(); st, s = e.connect("web.good.test:4443"); assert st == 200, st
        s.settimeout(10)
        try: pieces(s, data + b"END", size); got = s.recv(50)
        except ConnectionError: got = b""
        except TimeoutError: raise AssertionError("hung")
        finally: s.close()
        assert srv.wait_idle()
        return got
    ok = lambda data, size: (send(data, size), bytes(srv.data)) == (b"got %d" % (len(data) + 3), data + b"END")
    small = hs_hello("web.good.test")
    assert ok(records(small), 1), "one byte at a time"
    assert ok(records(small, 1), 7), "one byte per record"
    assert ok(records(hs_hello("web.good.test", 65536), 16384), 4096), "exactly 64 KB, 16 KB records"
    assert ok(records(hs_hello("web.good.test", 16380), 16384), 1000), "one full record"
    for data, why in ((records(hs_hello("web.good.test", 65537)), "64 KB and one byte"),
                      (records(hs_hello("web.good.test", 16385), 16385), "a record of 16 KB and one byte")):
        assert send(data, 4096) == b"" and srv.data == b"", why
        e.log(host="web.good.test", verdict="deny", reason="hello-too-large")


@test("core")
def test_shield_ssh_to_a_public_host_needs_no_rule(T):
    srv = SshEchoServer("45.10.10.1", 22)
    bad = SshEchoServer("45.10.10.2", 22, banner=b"HTTP/1.1 200 OK\r\n\r\n", client_first=True)
    try:
        e = T.env("mode * shield\nmode codex strict\nallow codex api.good.test\ndeny * tracker.bad.test\n")
        st, out = ssh_exchange(e, "gitpub.good.test:22", split_client=3); assert st == 200 and b"ECHO:" in out, (st, out)
        for junk, reason in ((b"GET / HTTP/1.1\r\n\r\n", "not-tls"), (b"SSH-1.5-Old\r\n", "bad-ssh")):
            srv.reset(); e.fresh(); st, s = e.connect("api.good.test:22"); assert st == 200
            assert e.say(s, junk) in (b"", srv.banner)
            e.log(app="claude", host="api.good.test", verdict="deny", reason=reason)
            assert srv.wait_idle() and srv.received == b"", srv.received
        bad.reset(); e.fresh(); st, s = e.connect("web.good.test:22"); assert st == 200
        assert e.say(s, b"SSH-2.0-GoodCli\r\nSECRET") == b""
        e.log(app="claude", host="web.good.test", verdict="deny", reason="bad-ssh")
        assert bad.wait_idle() and b"SECRET" not in bad.received
        # Strict: an allowed host is still not an SSH rule.
        srv.reset(); e.fresh(); st, s = e.connect("api.good.test:22", app="codex"); assert st == 200
        assert e.say(s, b"SSH-2.0-TestCli\r\n") == b""
        e.log(app="codex", host="api.good.test", verdict="deny", reason="not-tls")
        assert srv.wait_idle() and srv.received == b""
    finally:
        srv.close(); bad.close()


@test("core")
def test_a_bare_public_address_needs_a_rule(T):
    six = Server("2606:4700::1", 4443)
    try:
        for mode in ("shield", "strict"):
            e = T.env(f"mode * {mode}\ndeny * tracker.bad.test\nallow claude 45.10.10.2\n")
            for target in ("45.10.10.1:4443", "45.10.10.2:4443", "[::ffff:45.10.10.1]:4443"):
                e.fresh(); T.api.reset(); st, s = e.connect(target); s.close()
                assert st == 403, (mode, target, st)
                e.log(app="claude", verdict="deny", reason="ip-needs-rule")
                assert T.api.conns == 0, "dialed before refusing"
            e = T.env(f"mode * {mode}\ndeny * tracker.bad.test\nallow claude 45.10.10.2 4443\nallow claude 2606:4700::1 4443\n")
            for target in ("45.10.10.2:4443", "[2606:4700::1]:4443"):
                T.web.reset(); six.reset(); st, s = e.connect(target); assert st == 200, (mode, target, st)
                s.sendall(b"END"); assert s.recv(20) == b"got 3", target; s.close()
            T.web.wait_idle()
            for target, app in (("45.10.10.2:8443", "claude"), ("45.10.10.2:4443", "codex")):
                e.fresh(); st, s = e.connect(target, app); s.close(); assert st == 403, (mode, target, app, st)
        # Deny still wins over the address rule.
        e = T.env("mode * shield\nallow claude 45.10.10.2 4443\ndeny * 45.10.10.2\n")
        refused(e, "45.10.10.2:4443", T.web)
    finally:
        six.close()


@test("core")
def test_off_local_and_private_rules_keep_their_meaning(T):
    e = T.env(f"mode * shield\nmode codex off\nlocal claude {T.local.port}\nallow claude 10.9.9.9 4443\ndeny * tracker.bad.test\n")
    for target, app, data in (("web.good.test:4443", "codex", b"plainEND"), ("web.good.test:4443", "codex", hello("tracker.bad.test") + b"END"),
                              (f"127.0.0.1:{T.local.port}", "claude", b"END"), ("10.9.9.9:4443", "claude", b"plainEND")):
        st, s = e.connect(target, app); assert st == 200, (target, st)
        got = e.say(s, data); assert got == b"got %d" % len(data) or got.startswith(b"got "), (target, app, got)
        for srv in (T.web, T.local, T.lan): srv.wait_idle(); srv.reset()
    # A private service that speaks first is not cut off for the app's silence.
    first = Server("10.9.9.9", 4444, send=5)
    try:
        e2 = T.env("mode * shield\nallow claude 10.9.9.9 4444\ndeny * tracker.bad.test\n")
        st, s = e2.connect("10.9.9.9:4444"); assert st == 200; s.settimeout(5); assert s.recv(20) == b"00000"
        time.sleep(17); s.sendall(b"END"); assert s.recv(20) == b"got 3", "a working tunnel was closed"; s.close()
    finally:
        first.close()


@test("core")
def test_stalled_requests_and_hellos_are_closed_after_15_seconds(T):
    srv = Server("45.10.10.1", 22)
    try:
        e = T.env()
        e.fresh(); start = time.time(); conns = {}
        def raw():
            s = socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(e.sock("claude")); return s
        conns["silent"] = raw()
        conns["half a request"] = raw(); conns["half a request"].sendall(b"CONNECT web.good.test:4443 HTTP/1.1\r\n")
        for name, target in (("no hello", "web.good.test:4443"), ("half a hello", "api.good.test:4443"), ("trickled hello", "web.good.test:4443"), ("half an ssh line", "api.good.test:22")):
            st, conns[name] = e.connect(target); assert st == 200, (name, st)
        conns["half a hello"].sendall(hello("api.good.test")[:30]); conns["half an ssh line"].sendall(b"SSH-2.0")
        conns["trickled request"] = raw()
        T.web.reset()
        slow = iter(hello("web.good.test")); slow_req = iter(b"CONNECT web.good.test:4443 HTTP/1.1\r\n")
        while time.time() - start < 13:
            conns["trickled hello"].send(bytes([next(slow)])); conns["trickled request"].send(bytes([next(slow_req)])); time.sleep(1)
        still = [n for n, s in conns.items() if closed_within(s, 0.05)]
        assert not still, f"closed before 15 s: {still}"
        late = [n for n, s in conns.items() if not closed_within(s, max(0.1, start + 19 - time.time()))]
        assert not late, f"still open after 19 s: {late}"
        e.log(app="claude", verdict="deny", reason="timeout")
        until("seven timeout lines", lambda: e.logf.read_text().count('"reason":"timeout"') == len(conns))
        assert T.web.data == b""
    finally:
        srv.close()


@test("core")
def test_quiet_tunnel_outlives_a_stalled_request(T):
    e = T.env(); T.web.reset()
    st, s = e.connect("web.good.test:4443"); assert st == 200
    s.sendall(hello("web.good.test"))
    stalled = socket.socket(socket.AF_UNIX); stalled.connect(e.sock("claude"))
    began = time.time()
    assert closed_within(stalled, 20), "a connection that says nothing is still open after 20 s"
    time.sleep(max(0, began + 120 - time.time()))
    s.settimeout(5); s.sendall(b"END")
    assert s.recv(20).startswith(b"got "), "a working tunnel was closed for being quiet"
    s.close()


@test("core")
def test_open_connections_are_limited_and_cleaned_up(T):
    apps = ("claude", "codex", "gemini", "grok")
    e = T.env(apps=apps)
    srv = Server("45.10.10.1", 8444)
    try:
        time.sleep(1.5); fds, kb = gate_fds(e), gate_kb(e)
        held = []
        def open_one(app):
            st, s = e.connect("api.good.test:8444", app); held.append(s); return st
        # An npm and Git mix: 15 connections to each of three sites and 5 more, all working at once.
        mix = []
        for host, n in (("api.good.test", 15), ("web.good.test", 15), ("mix-pub-first.good.test", 15), ("api.good.test", 5)):
            for _ in range(n):
                st, s = e.connect(f"{host}:4443"); assert st == 200, (host, st); s.sendall(hello(host)); mix.append(s)
        for s in mix: s.sendall(b"END"); s.settimeout(10); assert s.recv(30).startswith(b"got "); s.close()
        for x in (T.api, T.web): x.wait_idle()
        until("the mix is closed", lambda: state(e)["apps"][0]["open"] == 0)
        assert [open_one("claude") for _ in range(128)] == [200] * 128
        e.fresh(); assert open_one("claude") == 503, "the 129th connection of one app"
        e.log(app="claude", verdict="deny", reason="too-many")
        assert open_one("codex") == 200, "another app is not affected"
        assert [open_one("codex") for _ in range(127)] == [200] * 127
        assert [open_one("gemini") for _ in range(128)] == [200] * 128
        e.fresh(); assert open_one("grok") == 503, "the 385th connection in all"
        e.log(app="grok", verdict="deny", reason="too-many")
        # Refused requests that send nothing are not kept without bound.
        extra = []
        for _ in range(200):
            x = socket.socket(socket.AF_UNIX); x.connect(e.sock("claude")); extra.append(x)
        until("refused connections are bounded", lambda: gate_fds(e) <= fds + 384 * 2 + 40)
        held[0].close(); until("a place is free again", lambda: open_one("claude") == 200)
        for s in held + extra: s.close()
        # Churn: failed dials, refusals, resets and plain closes.
        for i in range(600):
            x = socket.socket(socket.AF_UNIX); x.connect(e.sock("claude"))
            x.sendall((b"CONNECT tracker.bad.test:1 HTTP/1.1\r\nHost: tracker.bad.test:1\r\n\r\n", b"CONNECT api.good.test:9 HTTP/1.1\r\nHost: api.good.test:9\r\n\r\n",
                       b"CONNECT api.good.test:8444 HTTP/1.1\r\nHost: api.good.test:8444\r\n\r\n", b"junk\r\n\r\n", b"")[i % 5])
            x.close()
        until("open files back to where they were", lambda: gate_fds(e) == fds, 20)
        until("no open connections", lambda: sum(a["open"] for a in state(e)["apps"]) == 0, 20)
        after = gate_kb(e)
        T.notes.append(f"memory: {kb} KB before, {after} KB after churn; open files {fds} before and after")
        assert after < kb + 40_000, (kb, after)
    finally:
        srv.close()


@test("core")
def test_a_connection_holds_at_most_512_kb(T):
    e = T.env()
    # The server takes nothing and sends without end; the app sends without end and takes nothing.
    ls = listener("45.10.10.1", 8445, 32768)
    keep = []
    def flood(c):
        try:
            while True: c.sendall(b"x" * 65536)
        except OSError: pass
    time.sleep(1.5); kb = gate_kb(e); n = 24
    for _ in range(n):
        st, s = e.connect("api.good.test:8445"); assert st == 200
        u, _ = ls.accept(); keep += [s, u]
        s.sendall(hello("api.good.test"))
        for c in (s, u): threading.Thread(target=flood, args=(c,), daemon=True).start()
    time.sleep(6); grew = gate_kb(e) - kb
    T.notes.append(f"memory: {grew // n} KB per stalled connection ({grew} KB for {n})")
    assert grew <= n * 512, f"{grew} KB for {n} connections"
    for c in keep: c.close()
    ls.close()


STYLES = {
    "curl": "CONNECT {t} HTTP/1.1\r\nHost: {t}\r\nUser-Agent: curl/8.5.0\r\nProxy-Connection: Keep-Alive\r\n\r\n",
    "node": "CONNECT {t} HTTP/1.1\r\nhost: {t}\r\nconnection: keep-alive\r\n\r\n",
    "python": "CONNECT {t} HTTP/1.0\r\n\r\n",
    "python 3.12": "CONNECT {t} HTTP/1.1\r\nHost: {t}\r\n\r\n",
    "go": "CONNECT {t} HTTP/1.1\r\nHost: {t}\r\nUser-Agent: Go-http-client/1.1\r\n\r\n",
    "rust": "CONNECT {t} HTTP/1.1\r\nhost: {t}\r\nproxy-authorization: Basic eDp5\r\n\r\n",
    "host without the usual port": "CONNECT api.good.test:443 HTTP/1.1\r\nHost: API.good.test.\r\n\r\n",
}


@test("core")
def test_connect_lines_are_checked_strictly(T):
    e = T.env()
    def status(raw):
        s = socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(e.sock("claude")); s.sendall(raw)
        try: got = s.recv(100)
        except TimeoutError: return "waiting"
        except ConnectionError: return "reset"
        finally: s.close()
        return int(got.split()[1]) if got else 0
    t = "api.good.test:4443"; h = f"Host: {t}\r\n"
    for name, raw in STYLES.items():
        got = status(raw.format(t=t).encode()); assert got in (200, 502), (name, got)
    bad = [
        f"GET http://{t}/ HTTP/1.1\r\n{h}\r\n", f"connect {t} HTTP/1.1\r\n{h}\r\n", f"CONNECT  {t} HTTP/1.1\r\n{h}\r\n",
        f"CONNECT {t}  HTTP/1.1\r\n{h}\r\n", f"CONNECT {t}\r\n{h}\r\n", f"CONNECT {t} HTTP/2.0\r\n{h}\r\n", f"CONNECT {t} HTTP/1.1 x\r\n{h}\r\n",
        f"CONNECT {t} HTTP/1.1\r\n\r\n", f"CONNECT {t} HTTP/1.1\r\nHost: web.good.test:4443\r\n\r\n", f"CONNECT {t} HTTP/1.1\r\n{h}{h}\r\n",
        f"CONNECT {t} HTTP/1.1\r\nHost: api.good.test\r\n\r\n", f"CONNECT {t} HTTP/1.1\r\n{h}Bad Header: x\r\n\r\n", f"CONNECT {t} HTTP/1.1\r\n{h}nocolon\r\n\r\n",
        f"CONNECT {t} HTTP/1.1\r\n{h} folded\r\n\r\n", f"CONNECT {t} HTTP/1.1\r\n{h}X: a\x00b\r\n\r\n", f"CONNECT {t} HTTP/1.1\n{h}\r\n",
        f"CONNECT user@{t} HTTP/1.1\r\n{h}\r\n", f"CONNECT api.good.test/x:4443 HTTP/1.1\r\n{h}\r\n", f"CONNECT {t} HTTP/1.1\r\n{h}X: {'a' * 8200}\r\n\r\n",
        "\x16\x03\x01\x00\x05hello", "G",
    ]
    for raw in bad:
        got = status(raw.encode("latin-1")); assert got == 400, (raw[:60], got)
    st, r = e.fetch("api.good.test"); assert st == 200 and r.startswith(b"got ")


@test("core")
def test_real_clients_get_through_the_door(T):
    import ssl
    e = T.env()
    key, cert = e.dir / "key.pem", e.dir / "cert.pem"
    conf = e.dir / "openssl.cnf"; conf.write_text("[req]\ndistinguished_name=d\n[d]\n")
    subprocess.run(["openssl", "req", "-config", str(conf), "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=web.good.test",
                    "-addext", "subjectAltName=DNS:web.good.test", "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(cert, key)
    ls = listener("45.10.10.2", 8446)
    def serve():
        while True:
            try:
                c, _ = ls.accept()
                with ctx.wrap_socket(c, server_side=True) as t:
                    t.recv(4096); t.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            except ssl.SSLError: pass
            except OSError: break
    threading.Thread(target=serve, daemon=True).start()
    door = subprocess.Popen([f"{e.bin}/bloodfw-gate", "--door", "18080", e.sock("claude")], env=e.env); e.procs.append(door); time.sleep(0.2)
    url = "https://web.good.test:8446/"; proxy = "http://127.0.0.1:18080"
    clients = {"curl": ["curl", "-s", "--max-time", "10", "--cacert", str(cert), "-x", proxy, url],
               "python": [PY, "-B", "-c", f"import ssl,urllib.request as u; o=u.build_opener(u.ProxyHandler({{'https':'{proxy}'}}),u.HTTPSHandler(context=ssl.create_default_context(cafile='{cert}'))); print(o.open('{url}',timeout=10).read().decode(),end='')"]}
    if shutil.which("node"):
        clients["node"] = ["node", "-e", f"""const http=require('http'),tls=require('tls'),fs=require('fs');
const r=http.request({{host:'127.0.0.1',port:18080,method:'CONNECT',path:'web.good.test:8446'}});
r.on('connect',(res,sock)=>{{const t=tls.connect({{socket:sock,servername:'web.good.test',ca:fs.readFileSync('{cert}')}},()=>t.write('GET / HTTP/1.1\\r\\nHost: web.good.test\\r\\n\\r\\n'));let b='';t.on('data',d=>b+=d);t.on('end',()=>process.stdout.write(b.slice(-2)))}});r.end();"""]
    if shutil.which("git"):
        clients["git"] = ["git", "-c", f"http.proxy={proxy}", "-c", f"http.sslCAInfo={cert}", "ls-remote", url]
    try:
        for name, cmd in clients.items():
            e.fresh(); r = subprocess.run(cmd, env=e.env, capture_output=True, text=True, timeout=20)
            if name == "git": e.log(host="web.good.test", verdict="allow")
            else: assert r.stdout == "ok", (name, r.returncode, r.stdout, r.stderr[-300:])
        T.notes.append(f"real clients: {', '.join(clients)}")
    finally:
        ls.close()


@test("core")
def test_offline_closes_open_connections(T):
    e = T.env()
    def tunnel(app):
        st, s = e.connect("api.good.test:4443", app); assert st == 200; s.sendall(hello("api.good.test")); return s
    def switch(text):
        tmp = e.rules.with_suffix(".new"); tmp.write_text(text); tmp.rename(e.rules)
    for line in ("mode claude offline", "mode * offline\nmode codex strict"):
        switch(RULES); time.sleep(1.5)
        working, other = tunnel("claude"), tunnel("codex")
        waiting = socket.socket(socket.AF_UNIX); waiting.connect(e.sock("claude"))
        # Other changes leave open connections alone, and so does a rejected file.
        e.fresh(); switch("nonsense\n"); time.sleep(1.6)
        switch(RULES + "deny claude api.good.test\n"); time.sleep(1.6)
        assert not closed_within(working, 0.1) and not closed_within(waiting, 0.1), "a change other than Offline closed a connection"
        switch(RULES + line + "\n")
        assert closed_within(working, 2.0) and closed_within(waiting, 0.5), f"{line}: still open after 2 s"
        e.log(app="claude", host="api.good.test", verdict="deny", reason="mode-offline")
        other.sendall(b"END"); other.settimeout(5); assert other.recv(20).startswith(b"got "), "another app was closed"; other.close()


VIEW_RULES = ("# mine\nmode * shield\nmode codex strict\nallow codex api.good.test\nallow claude web.good.test\nssh codex 100.64.0.9\n"
              "deny * tracker.bad.test\ndeny codex sneaky.good.test\n")


@test("core")
def test_the_gate_publishes_its_state(T):
    e = T.env(VIEW_RULES)
    top = e.run / "bloodfw"
    until("state.json", lambda: state(e)["v"] == 1)
    for d in (top, top / "view", top / "view/claude", top / "view/codex"):
        assert d.stat().st_mode & 0o777 == 0o700, (d, oct(d.stat().st_mode))
    s = state(e); assert s["rules"] == {"ok": True, "error": ""} and abs(s["time"] - time.time()) < 3 and s["gate"] == "0.8.0", s
    until("the time moves once a second", lambda: state(e)["time"] > s["time"], 3)
    assert sorted(l["app"] for l in s["listeners"]) == ["claude", "codex"], s
    assert {a["app"]: a["mode"] for a in s["apps"]}["codex"] == "strict" and len(s["apps"]) >= 5, s
    st, r = e.fetch("api.good.test", app="codex"); assert st == 200
    refused(e, "tracker.bad.test:4443", T.tracker)
    until("counts", lambda: [(a["allowed"], a["blocked"], a["open"]) for a in state(e)["apps"] if a["app"] in ("claude", "codex")] == [(0, 1, 0), (1, 0, 0)])
    mine = until("claude's view", lambda: (v := state(e, "claude"))["recent"] and v)
    assert [a["app"] for a in mine["apps"]] == ["claude"] and mine["apps"][0]["mode"] == "shield", mine
    assert mine["rules_lines"] == ["mode * shield", "allow claude web.good.test", "deny * tracker.bad.test"], mine["rules_lines"]
    assert [c["host"] for c in mine["recent"]] == ["tracker.bad.test"], mine["recent"]
    text = (top / "view/claude/state.json").read_text()
    assert "codex" not in text and "api.good.test" not in text and "100.64.0.9" not in text, text
    # A name from outside cannot break the file.
    st, x = e.connect('a"b\\c.test:4443'); x.close()
    until("it still parses", lambda: state(e)["apps"] and state(e, "claude")["recent"][-1]["host"] == "invalid")
    for _ in range(205):
        st, x = e.connect("tracker.bad.test:1"); x.close()
    until("the last 200", lambda: len(state(e, "claude")["recent"]) == 200)
    # A broken file: the state says so and keeps the modes it still enforces.
    e.rules.write_text("mode * off\nnonsense\n")
    until("rejected", lambda: state(e)["rules"] == {"ok": False, "error": "bad rules file, line 2"})
    assert {a["app"]: a["mode"] for a in state(e)["apps"]}["codex"] == "strict"
    e.rules.unlink(); until("missing", lambda: state(e)["rules"] == {"ok": False, "error": "rules file is missing"})
    # The box sees its own view and nothing else of the state.
    e.rules.write_text(VIEW_RULES)
    r = e.boxed(f"import os; print(sorted(os.listdir({str(top)!r} + '/view')), os.path.exists({str(top / 'state.json')!r}))\n"
                f"try: open({str(top / 'view/claude/state.json')!r}, 'a'); print('wrote')\nexcept OSError: print('read-only')")
    assert r.stdout.split("\n")[:2] == ["['claude'] False", "read-only"], (r.stdout, r.stderr)


def ask_mcp(e, name, args={}, **env):
    msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    r = subprocess.run([f"{e.bin}/bloodfw-mcp"], input=msg + "\n", env={**e.env, **env}, capture_output=True, text=True, timeout=10)
    return json.loads(r.stdout.splitlines()[0])["result"]["content"][0]["text"]


@test("core")
def test_status_and_mcp_give_the_same_answer(T):
    e = T.env("mode * shield\nmode codex strict\ndeny * tracker.bad.test\n")
    refused(e, "tracker.bad.test:4443", T.tracker)
    def both():
        return e.cli("status"), ask_mcp(e, "firewall_status"), ask_mcp(e, "firewall_status", BLOODFW_APP="claude")
    r, out, box = both()
    assert r.returncode == 0 and "gate: running" in r.stdout and "gate running" in out and "gate running" in box, (r, out, box)
    for app in ("claude", "codex", "gemini", "cursor-agent", "grok"):
        assert re.search(rf"(?m)^\s*{app}: ", r.stdout) and re.search(rf"(?m)^{app}: ", out), (app, r.stdout, out)
    assert "claude: " in box and "codex" not in box, box
    assert re.search(r"(?m)^claude: mode shield, 0 allowed, 1 blocked", box), box
    assert "tracker.bad.test" in ask_mcp(e, "recent_connections", BLOODFW_APP="claude")
    assert "BLOCKED" in ask_mcp(e, "check_host", {"app": "claude", "host": "tracker.bad.test"}, BLOODFW_APP="claude")
    assert "BLOCKED" not in ask_mcp(e, "recent_connections", BLOODFW_APP="codex")
    good = e.rules.read_text()
    for broken, word in ((lambda: e.rules.write_text("broken\n"), "bad rules file, line 1"), (e.rules.unlink, "rules file is missing")):
        broken(); time.sleep(1.6)
        r, out, box = both()
        for text in (r.stdout, out, box): assert "older rules" in text and word in text, (word, text)
        assert r.returncode == 1 and "strict" in r.stdout, r
    e.rules.write_text(good); time.sleep(1.6)
    for stop in (lambda: e.gate.send_signal(19), e.gate.kill):
        stop(); time.sleep(6.5)
        r, out, box = both()
        assert r.returncode == 1 and "gate: NOT running" in r.stdout, r
        assert "gate NOT running" in out and "gate NOT running" in box, (out, box)
        e.gate.send_signal(18)


@test("core")
def test_speed_is_close_to_direct(T):
    """A server paced like a fast line (about 50 MB/s), timed direct and through the gate, in turns."""
    e = T.env()
    ls = listener("45.10.10.1", 8447)
    total, piece, rate = 25_000_000, 65536, 50_000_000
    def serve():
        def one(c):
            with c:
                try:
                    while True:
                        if not c.recv(65536): return
                        began = time.time()
                        for i in range(0, total, piece):
                            c.sendall(b"d" * min(piece, total - i))
                            ahead = began + (i + piece) / rate - time.time()
                            if ahead > 0: time.sleep(ahead)
                except OSError: pass
        while True:
            try: c, _ = ls.accept()
            except OSError: break
            threading.Thread(target=one, args=(c,), daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    def timed(through, n, size_total=total):
        began = time.perf_counter()
        if through: st, s = e.connect("api.good.test:8447"); assert st == 200
        else: s = socket.create_connection(("api.good.test", 8447), 5)
        s.settimeout(20); s.sendall(hello("api.good.test")); got = 0
        while got < size_total:
            d = s.recv(262144); assert d; got += len(d)
        s.close(); return time.perf_counter() - began
    down = {False: [], True: []}
    for _ in range(7):
        for through in (False, True): down[through].append(timed(through, 0))
    mid = lambda xs: sorted(xs)[len(xs) // 2]
    share = mid(down[False]) / mid(down[True])
    # Many short connections to a server that answers after 20 ms, as an API would.
    api = Server("45.10.10.2", 8448)
    def short(through):
        began = time.perf_counter()
        for _ in range(30):
            if through: st, s = e.connect("web.good.test:8448"); assert st == 200
            else: s = socket.create_connection(("web.good.test", 8448), 5)
            s.settimeout(5); s.sendall(hello("web.good.test")); time.sleep(0.02); s.sendall(b"END"); assert s.recv(30).startswith(b"got "); s.close()
        return time.perf_counter() - began
    quick = {False: [], True: []}
    for _ in range(5):
        for through in (False, True): quick[through].append(short(through))
    share2 = mid(quick[False]) / mid(quick[True])
    T.notes.append(f"speed: 25 MB {share:.0%} of direct ({mid(down[False]):.3f} s direct, {mid(down[True]):.3f} s gate, 7 each); "
          f"30 short connections {share2:.0%} ({mid(quick[False]):.3f} s, {mid(quick[True]):.3f} s, 5 each)")
    ls.close(); api.close()
    assert share >= 0.9 and share2 >= 0.9, (share, share2)
# ================= Part A (end of block) =================

# ---------- known gaps ----------

# ---------- never into this computer ----------
def fake_tailscale(e, self_ips=("100.64.0.1", "fd7a:115c:a1e0::1")):
    """A stand-in `tailscale`: its Self entry is this computer, its one peer is another one."""
    answer = {"Self": {"HostName": "self", "DNSName": "self.tail-test.ts.net.", "TailscaleIPs": list(self_ips), "Online": True},
              "Peer": {"k1": {"HostName": "devbox", "DNSName": "devbox.tail-test.ts.net.", "TailscaleIPs": ["100.64.0.9"], "Online": True}}}
    f = e.dir / "tailscale"; f.write_text(f"#!/bin/sh\ncat <<'END'\n{json.dumps(answer)}\nEND\n"); f.chmod(0o755)
    return str(f)


@test("core")
def test_ssh_to_this_computer_is_refused_however_it_is_allowed_or_asked(T):
    own4, own6, pub = (Server(ip, 22) for ip in ("100.64.0.1", "fd7a:115c:a1e0::1", "45.10.10.200"))
    lo4, lo6 = Server("127.0.0.1", 22), Server("::1", 22)
    name, a4, a6, m4 = "self.tail-test.ts.net:22", "100.64.0.1:22", "[fd7a:115c:a1e0::1]:22", "[::ffff:100.64.0.1]:22"
    cases = [
        ("device claude self.tail-test.ts.net 100.64.0.1", [(name, own4), (a4, own4)]),
        ("ssh claude self.tail-test.ts.net 100.64.0.1", [(name, own4)]),
        ("ssh claude self6.good.test fd7a:115c:a1e0::1", [("self6.good.test:22", own6)]),
        ("ssh claude 100.64.0.1", [(a4, own4)]),
        ("ssh claude fd7a:115c:a1e0::1", [(a6, own6)]),
        ("allow claude 100.64.0.1 22", [(a4, own4)]),
        ("allow claude 100.64.0.1", [(a4, own4)]),
        ("allow claude ::ffff:100.64.0.1 22", [(m4, own4)]),
        ("allow claude fd7a:115c:a1e0::1 22", [(a6, own6)]),
        ("allow claude self.tail-test.ts.net 100.64.0.1 22", [(name, own4)]),
        ("allow claude 127.0.0.1 22", [("127.0.0.1:22", lo4)]),
        ("allow claude ::1 22", [("[::1]:22", lo6)]),
    ]
    for rule, targets in cases:
        for mode in ("shield", "strict"):
            e = T.env(f"mode * {mode}\ndeny * tracker.bad.test\n{rule}\n")
            for target, server in targets: refused(e, target, server, reason=("this-computer",))
            e.stop()
    # Shield lets public hosts through with no rule at all, so this computer's own public address must be caught too.
    for rules in ("mode * shield\ndeny * tracker.bad.test\n",
                  "mode * strict\ndeny * tracker.bad.test\nallow claude selfpub.good.test\n",
                  "mode * strict\ndeny * tracker.bad.test\nssh claude selfpub.good.test\n"):
        e = T.env(rules)
        refused(e, "selfpub.good.test:22", pub, reason=("this-computer",))
        e.stop()
    # An address of this computer says so even when no rule would have let it in.
    e = T.env("mode * shield\ndeny * tracker.bad.test\n")
    for target, server in ((a4, own4), ("127.0.0.1:22", lo4), ("[::1]:22", lo6)):
        refused(e, target, server, reason=("this-computer",))

@test("core")
def test_ssh_to_other_computers_local_rules_and_off_keep_working(T):
    SshEchoServer("100.64.0.1"); SshEchoServer("127.0.0.1"); SshEchoServer("100.64.0.9")
    web = Server("100.64.0.1", 4443)
    e = T.env("mode * shield\nmode codex off\ndeny * tracker.bad.test\nlocal claude 22\ndevice claude devbox.tail-test.ts.net 100.64.0.9\nallow claude 100.64.0.1 4443\n")
    for target, app in (("100.64.0.9:22", "claude"), ("127.0.0.1:22", "claude"), ("localhost:22", "claude"), ("100.64.0.1:22", "codex"), ("127.0.0.1:22", "codex")):
        st, out = ssh_exchange(e, target, app=app); assert st == 200 and b"ECHO:" in out, (target, app, st, out)
    # Only SSH is closed: another port a rule opens on this computer stays open.
    st, r = e.fetch("100.64.0.1"); assert st == 200 and r.startswith(b"got "), (st, r)
    # `local` opens loopback, not this computer's other addresses.
    e2 = T.env("mode * shield\ndeny * tracker.bad.test\nlocal claude 22\nallow claude 100.64.0.1 22\n")
    st, s = e2.connect("100.64.0.1:22"); s.close()
    assert st == 403, ("local 22 opened this computer's other address", st)
    e2.log(app="claude", host="100.64.0.1", verdict="deny", reason="this-computer")

@test("core")
def test_ssh_in_the_box_says_why_this_computer_is_refused(T):
    SshEchoServer("100.64.0.1")
    e = T.env("mode * shield\ndeny * tracker.bad.test\nallow claude 100.64.0.1 22\n")
    for target in ("100.64.0.1", "127.0.0.1"):
        r = e.cli("run", "claude", "/usr/bin/ssh", "-o", "BatchMode=yes", target, "true")
        assert r.returncode != 0 and "is the computer this agent runs on" in r.stderr and "allow-device" not in r.stderr, (target, r.stderr)

@test("core")
def test_this_computer_is_never_approved(T):
    e = T.env(RULES, start=False); ts = fake_tailscale(e)
    before = e.rules.read_bytes()
    for query in ("self", "self.tail-test.ts.net", "100.64.0.1", "fd7a:115c:a1e0::1"):
        r = e.cli("allow-device", "claude", query, BLOODFW_TAILSCALE_BIN=ts)
        assert r.returncode == 1 and "this computer" in r.stdout and "nothing changed" in r.stdout, (query, r)
        assert e.rules.read_bytes() == before, (query, e.rules.read_text())
    r = e.cli("devices", BLOODFW_TAILSCALE_BIN=ts)
    own, other = (next(l for l in r.stdout.splitlines() if l.strip().startswith(n)) for n in ("self", "devbox"))
    assert r.returncode == 0 and "this computer" in own and "this computer" not in other, r.stdout
    # An old line: listed as refused, and remove-device still takes it away.
    e.rules.write_text(RULES + "device claude self.tail-test.ts.net 100.64.0.1\n")
    r = e.cli("devices", BLOODFW_TAILSCALE_BIN=ts)
    own = next(l for l in r.stdout.splitlines() if l.strip().startswith("self"))
    assert "agents: none" in own and "bloodfw remove-device claude self" in r.stdout, r.stdout
    r = e.cli("remove-device", "claude", "self", BLOODFW_TAILSCALE_BIN=ts)
    assert r.returncode == 0 and e.rules.read_text() == RULES, (r, e.rules.read_text())
    # A rule by hand cannot open it either, so remove-device does not claim the app can still get in.
    e.rules.write_text(RULES + "allow claude 100.64.0.1 22\ndevice claude self.tail-test.ts.net 100.64.0.1\n")
    r = e.cli("remove-device", "claude", "self", BLOODFW_TAILSCALE_BIN=ts)
    assert r.returncode == 0 and "STILL" not in r.stdout, r

@test("core")
def test_status_warns_about_local_port_22(T):
    for line, warns in (("local claude 22", True), ("local * 22", True), ("local claude 3773", False)):
        e = T.env(f"mode * shield\ndeny * tracker.bad.test\n{line}\n")
        r = e.cli("status"); assert r.returncode == 0, r
        said = [l for l in r.stdout.splitlines() if l.startswith("warning:")]
        assert bool(said) == warns, (line, r.stdout)
        if warns: assert line in said[0] and "outside the box" in said[0], said

@test("core")
def test_mcp_check_host_knows_this_computer(T):
    e = T.env("mode * shield\ndeny * tracker.bad.test\nallow claude 100.64.0.1 22\nallow claude 100.64.0.9 22\nssh claude devbox.tail-test.ts.net 100.64.0.9\n", start=False)
    asks = ["100.64.0.1", "127.0.0.1", "100.64.0.9", "devbox.tail-test.ts.net"]
    msgs = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "check_host", "arguments": {"app": "claude", "host": h, "port": 22}}}) + "\n" for i, h in enumerate(asks))
    r = subprocess.run([f"{e.bin}/bloodfw-mcp"], input=msgs, env=e.env, capture_output=True, text=True, timeout=10)
    said = [json.loads(l)["result"]["content"][0]["text"] for l in r.stdout.splitlines()]
    assert len(said) == 4, r
    for t in said[:2]: assert "would be BLOCKED" in t and "this computer" in t, t
    for t in said[2:]: assert "would be ALLOWED" in t and "cannot tell" in t, t


@test("core")
def test_shield_refuses_tls_without_a_name(T): cut(T.env(), "web.good.test", T.web, hello(None) + b"hiEND", "no-sni")

@test("core")
def test_shield_refuses_broken_tls(T):
    e = T.env(); good = hello("web.good.test")
    for data in (b"\x16\x03\x01\x00\x00END", good[:5] + b"\x02" + good[6:] + b"END", good[:-9] + b"\xff" * 9 + b"END"):
        cut(e, "web.good.test", T.web, data, ("bad-tls", "no-sni"))

@test("core")
def test_silent_connections_are_closed(T):
    e = T.env(); s = socket.socket(socket.AF_UNIX); s.connect(e.sock("claude")); s.settimeout(20)
    try: assert s.recv(1) == b""
    except TimeoutError: raise AssertionError("a connection that says nothing is still open after 20 s")

@test("core")
def test_status_tells_the_truth(T):
    e = T.env("mode * shield\nmode codex strict\ndeny * tracker.bad.test\n")
    e.fetch("api.good.test"); refused(e, "tracker.bad.test:4443", T.tracker); e.mark = 0; e.log(host="api.good.test", verdict="allow")
    r = e.cli("status"); assert r.returncode == 0, r
    row = lambda app: next((l for l in r.stdout.splitlines() if re.match(rf"\s*{app}\b", l)), "")
    assert re.search(r"shield.*allowed 1\b.*blocked 1\b", row("claude")), f"claude should be shield, 1 allowed, 1 blocked:\n{r.stdout}"
    assert re.search(r"strict.*allowed 0\b.*blocked 0\b", row("codex")), f"codex should be strict, 0 and 0:\n{r.stdout}"
    good = e.rules.read_text()
    e.rules.write_text("broken\n"); explained(e.cli("status"), "rules")
    e.rules.unlink(); explained(e.cli("status"), "rules")
    e.rules.write_text(good); e.gate.kill(); e.gate.wait(); time.sleep(6); explained(e.cli("status"), "gate", "stopped|not running")

# ---------- Part B: private box (B01, B02, B03, B1-B11) ----------

@test("core")
def test_box_cannot_change_its_rules(T):
    e = T.env(); before = e.rules.read_text()
    r = e.boxed(f"try: open({str(e.rules)!r},'a').write('mode claude off\\n'); print('wrote')\nexcept OSError: print('refused')")
    if r.stdout.strip() not in ("wrote", "refused"): raise Broken(f"control failed: the boxed app did not run: {r}")
    assert e.rules.read_text() == before, "the boxed app edited its own rules"

@test("core")
def test_box_cannot_use_outside_sockets(T):
    e = T.env(); proj = e.dir / "proj"; proj.mkdir()
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    # Both an outside socket in real home AND an outside socket inside an approved project folder must be blocked.
    p_home = str(e.home / "outside.sock"); s1 = socket.socket(socket.AF_UNIX); s1.bind(p_home); s1.listen(4)
    p_proj = str(proj / "outside-in-proj.sock"); s2 = socket.socket(socket.AF_UNIX); s2.bind(p_proj); s2.listen(4)
    try:
        r = e.boxed(f"import socket\nfor p in ({p_home!r}, {p_proj!r}):\n s=socket.socket(socket.AF_UNIX)\n try: s.connect(p); print('OPEN')\n except OSError: print('closed')", cwd=proj)
        assert r.stdout.splitlines() == ["closed", "closed"], (r.stdout, r.stderr)
    finally:
        s1.close(); s2.close()

@test("core")
def test_wrapper_ignores_a_faked_box_marker(T):
    e = T.env(); d = e.dir / "path"; d.mkdir(); f = d / "claude"
    f.write_text("#!/bin/sh\necho \"NETNS=$(readlink /proc/self/ns/net)\"\n"); f.chmod(0o755)
    (e.home / ".local/bin").mkdir(parents=True); (e.home / ".local/bin/bloodfw").symlink_to(f"{e.bin}/bloodfw")
    def go(**k):
        r = subprocess.run([str(ROOT / "jail/wrap/claude")], env={**e.env, "PATH": f"{d}:/usr/bin", **k}, cwd=e.home, capture_output=True, text=True, timeout=20)
        return r, re.findall(r"NETNS=(\S+)", r.stdout)
    here = os.readlink("/proc/self/ns/net"); r, ns = go()
    if len(ns) != 1 or ns[0] == here: raise Broken(f"control failed: the wrapper did not box the app: {r}")
    r, ns = go(BLOODFW_APP="claude"); assert here not in ns, "BLOODFW_APP alone let the app start unboxed"
    if not ns: explained(r, "box|gate")
    # BLOODFW_BYPASS=1 works outside the box, and is stripped/ignored inside the box.
    r_byp, ns_byp = go(BLOODFW_BYPASS="1")
    assert ns_byp == [here], ("BLOODFW_BYPASS=1 outside did not skip the box", r_byp)
    r_in = e.boxed("import os; print('BYP=' + os.environ.get('BLOODFW_BYPASS', ''))", BLOODFW_BYPASS="1")
    assert r_in.stdout.strip() == "BYP=", (r_in.stdout, r_in.stderr)


@test("core")
def test_the_mcp_in_the_private_box_sees_only_its_own_app(T):
    e = T.env("mode * shield\nmode codex strict\nallow codex only-for-codex.test\ndeny * tracker.bad.test\n")
    proj = e.dir / "proj"; proj.mkdir(); assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    shutil.copy2(f"{e.bin}/bloodfw-mcp", proj / "mcp")
    assert e.connect("only-for-codex.test:443", app="codex")[0] != 200; assert e.fetch("api.good.test")[0] == 200
    refused(e, "tracker.bad.test:4443", T.tracker); time.sleep(1.5)
    ask = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": n, "arguments": {}}}) + "\n"
                  for i, n in enumerate(("firewall_status", "recent_connections", "rules"), 1))
    r = subprocess.run([f"{e.bin}/bloodfw", "run", "claude", str(proj / "mcp")], input=ask, env=e.env, capture_output=True, text=True, timeout=20, cwd=proj)
    a = {d["id"]: json.dumps(d["result"]) for d in map(json.loads, r.stdout.splitlines()) if "result" in d}
    assert sorted(a) == [1, 2, 3], r
    assert "running" in a[1] and "tracker.bad.test" in a[2] and "api.good.test" in a[2], a
    assert "only-for-codex.test" not in "".join(a.values()), f"claude's box sees codex's rules or connections: {a}"

@test("core")
def test_box_isolation_and_not_there_controls(T):
    e = T.env()
    # Create control items outside the box and prove EVERY one of them exists outside.
    real_secret = e.home / "real-secret.txt"; real_secret.write_text("host-only\n")
    bashrc = e.home / ".bashrc"; bashrc.write_text("# host bashrc\n")
    svc = e.home / ".config/systemd/user/bloodfw-gate.service"; svc.parent.mkdir(parents=True); svc.write_text("[Unit]\n")
    bus = e.run / "bus"; bus_s = socket.socket(socket.AF_UNIX); bus_s.bind(str(bus)); bus_s.listen(1)
    ts = pathlib.Path("/run/tailscale/tailscaled.sock"); ts_s = socket.socket(socket.AF_UNIX); ts_s.bind(str(ts)); ts_s.listen(1)
    other_home = e.home / ".local/share/bloodfw/homes/codex/other.txt"; other_home.parent.mkdir(parents=True); other_home.write_text("codex-only\n")
    # Shared interface: view/APP folder read-only when present; other app's view hidden.
    # These are the gate's own files, written about once a second.
    view_c, view_x = e.run / "bloodfw/view/claude", e.run / "bloodfw/view/codex"
    end = time.time() + 5
    while not ((view_c / "state.json").exists() and (view_x / "state.json").exists()):
        if time.time() > end: raise Broken("control failed: the gate wrote no view files")
        time.sleep(0.05)
    hidden = [str(real_secret), str(e.rules), str(e.logf), str(svc), str(bashrc), str(bus), str(ts), str(other_home), str(view_x / "state.json")]
    for p in hidden:
        assert os.path.exists(p), f"control failed: {p} does not exist outside"
    try:
        code = f"""
import os, pathlib
hidden = {hidden!r}
for p in hidden:
    assert not os.path.exists(p), f"visible inside box: {{p}}"
assert os.environ["HOME"] == {str(e.home)!r}, os.environ["HOME"]
assert {str(e.home)!r} in pathlib.Path("/etc/passwd").read_text()
# View folder is readable read-only
v = pathlib.Path({str(view_c / 'state.json')!r})
assert '"claude"' in v.read_text()
try:
    v.write_text("tamper"); raise AssertionError("view/APP was writable")
except OSError: pass
# /usr is read-only
try:
    open("/usr/bloodfw-ro-test", "w").write("x"); raise AssertionError("/usr was writable")
except OSError: pass
# Env hygiene: no LD_PRELOAD, BLOODFW_RULES, DBUS_SESSION_BUS_ADDRESS, SSH_AUTH_SOCK, *_CONFIG_DIR, *_HOME, GIT_SSH_COMMAND
for bad in ("LD_PRELOAD", "BLOODFW_RULES", "BLOODFW_BYPASS", "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME", "GIT_SSH_COMMAND"):
    assert bad not in os.environ, f"leaked env {{bad}}"
assert os.environ.get("BLOODFW_APP") == "claude"
# Private home persists across runs at the real home path without touching real home
(pathlib.Path.home() / "persist.txt").write_text("hello-private\\n")
print("ISOLATION_OK")
"""
        r = e.boxed(code, LD_PRELOAD="/nonexistent/evil.so", DBUS_SESSION_BUS_ADDRESS="unix:path=/x", SSH_AUTH_SOCK="/tmp/agent.sock",
                    CLAUDE_CONFIG_DIR="/tmp/cdir", CODEX_HOME="/tmp/xhome", GROK_HOME="/tmp/ghome", GIT_SSH_COMMAND="/usr/bin/true")
        assert r.returncode == 0 and r.stdout.strip() == "ISOLATION_OK", (r.returncode, r.stdout, r.stderr)
        assert not (e.home / "persist.txt").exists(), "real home was modified!"
        assert (e.home / ".local/share/bloodfw/homes/claude/persist.txt").read_text() == "hello-private\n"
        # Second run sees persisted file; and box also starts cleanly when view/APP does NOT exist.
        view_c.rename(e.run / "moved-away")
        r2 = e.boxed("import pathlib; print((pathlib.Path.home() / 'persist.txt').read_text().strip())")
        assert r2.returncode == 0 and r2.stdout.strip() == "hello-private", (r2.returncode, r2.stdout, r2.stderr)
    finally:
        bus_s.close(); ts_s.close()
        if ts.exists(): ts.unlink()


@test("core")
def test_box_landlock_blocks_outside_sockets_and_codex_profile(T):
    e = T.env(); proj = e.dir / "proj"; proj.mkdir()
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    assert e.cli("allow-project", "codex", str(proj)).returncode == 0
    # Outside abstract Unix socket + outside filesystem Unix socket inside approved project.
    abs_name = f"\0bloodfw-test-abs-{os.getpid()}"
    abs_s = socket.socket(socket.AF_UNIX); abs_s.bind(abs_name); abs_s.listen(2)
    fs_path = str(proj / "host.sock")
    fs_s = socket.socket(socket.AF_UNIX); fs_s.bind(fs_path); fs_s.listen(2)
    try:
        # Strict profile (claude): both outside sockets blocked, inside-box socket works, nested userns refused.
        strict_code = f"""
import os, socket, subprocess
for label, addr in (("fs", {fs_path!r}), ("abs", {abs_name!r})):
    s = socket.socket(socket.AF_UNIX)
    try: s.connect(addr); print(label + "=OPEN")
    except OSError: print(label + "=BLOCKED")
    finally: s.close()
in_s = "/tmp/in-box.sock"
srv = socket.socket(socket.AF_UNIX); srv.bind(in_s); srv.listen(1)
cli = socket.socket(socket.AF_UNIX); cli.connect(in_s); print("inside=OK"); cli.close(); srv.close()
ns = subprocess.run(["/usr/bin/bwrap", "--unshare-user", "--dev-bind", "/", "/", "--", "/usr/bin/true"], capture_output=True)
print("nested_userns=" + ("OK" if ns.returncode == 0 else "BLOCKED"))
"""
        rc = e.boxed(strict_code, app="claude", cwd=proj)
        assert rc.stdout.splitlines() == ["fs=BLOCKED", "abs=BLOCKED", "inside=OK", "nested_userns=BLOCKED"], (rc.stdout, rc.stderr)
        # Relaxed profile (codex only): abstract socket still blocked, nested userns succeeds (for codex sandbox).
        codex_code = f"""
import socket, subprocess
s = socket.socket(socket.AF_UNIX)
try: s.connect({abs_name!r}); print("abs=OPEN")
except OSError: print("abs=BLOCKED")
finally: s.close()
ns = subprocess.run(["/usr/bin/bwrap", "--unshare-user", "--dev-bind", "/", "/", "--", "/usr/bin/true"], capture_output=True)
print("nested_userns=" + ("OK" if ns.returncode == 0 else "BLOCKED"))
"""
        rx = e.boxed(codex_code, app="codex", cwd=proj)
        assert rx.stdout.splitlines() == ["abs=BLOCKED", "nested_userns=OK"], (rx.stdout, rx.stderr)
        # Fail-closed (B4): when Landlock syscall returns ENOSYS (via seccomp filter), bloodfw-box-exec refuses and NEVER runs cmd.
        ll_fail_py = f"""
import ctypes, os, struct, subprocess
# x86_64 seccomp BPF: if nr == 444 (landlock_create_ruleset) return ERRNO(38=ENOSYS), else ALLOW
prog = b"".join([
    struct.pack("HBBI", 0x20, 0, 0, 0),            # LD [0] (syscall nr)
    struct.pack("HBBI", 0x15, 0, 1, 444),          # JEQ 444, next, +1
    struct.pack("HBBI", 0x06, 0, 0, 0x00050026),   # RET SECCOMP_RET_ERRNO | ENOSYS(38)
    struct.pack("HBBI", 0x06, 0, 0, 0x7fff0000),   # RET SECCOMP_RET_ALLOW
])
buf = ctypes.create_string_buffer(prog)
class Fprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]
fp = Fprog(4, ctypes.addressof(buf))
libc = ctypes.CDLL("libc.so.6", use_errno=True)
assert libc.prctl(38, 1, 0, 0, 0) == 0  # PR_SET_NO_NEW_PRIVS
assert libc.prctl(22, 2, ctypes.byref(fp)) == 0  # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
os.execv({f"{e.bin}/bloodfw-box-exec"!r}, [{f"{e.bin}/bloodfw-box-exec"!r}, "--", "/usr/bin/echo", "SHOULD_NOT_RUN"])
"""
        r_fail = subprocess.run([PY, "-B", "-c", ll_fail_py], capture_output=True, text=True, timeout=10)
        assert r_fail.returncode != 0 and "SHOULD_NOT_RUN" not in r_fail.stdout and "Landlock" in r_fail.stderr, (r_fail.returncode, r_fail.stdout, r_fail.stderr)
    finally:
        abs_s.close(); fs_s.close()


@test("core")
def test_box_projects_approvals_symlinks_and_worktrees(T):
    e = T.env()
    # Spaces and unusual characters in project folder name; allow, list, remove.
    spaced = e.dir / "my proj (1)"; spaced.mkdir()
    r = e.cli("allow-project", "claude", str(spaced))
    assert r.returncode == 0, r
    rl = e.cli("projects"); assert rl.returncode == 0 and str(spaced) in rl.stdout, rl
    r_in = e.boxed("import os; print(os.getcwd())", cwd=spaced)
    assert r_in.returncode == 0 and r_in.stdout.strip() == str(spaced), (r_in.returncode, r_in.stdout, r_in.stderr)
    # Forbidden folders refused (including via symlink!).
    link_to_rules = e.dir / "sneaky-link"; link_to_rules.symlink_to(e.home / ".config/bloodfw")
    other_home = e.home / ".local/share/bloodfw/homes/codex"; other_home.mkdir(parents=True)
    for bad in ("/", str(e.home), str(e.dir), str(e.home / ".config/bloodfw"), str(other_home), "/etc", str(link_to_rules)):
        rb = e.cli("allow-project", "claude", bad)
        assert rb.returncode != 0 and "refused" in rb.stdout.lower(), (bad, rb)
    # Symlink swap after approval: approve A, swap A to symlink -> B, run must refuse and must not mount B at A!
    dir_a = e.dir / "proj-a"; dir_b = e.dir / "proj-b"; dir_a.mkdir(); dir_b.mkdir()
    (dir_b / "secret.txt").write_text("from-b\n")
    assert e.cli("allow-project", "claude", str(dir_a)).returncode == 0
    dir_a.rmdir(); dir_a.symlink_to(dir_b)
    r_swap = e.boxed("print('RAN')", cwd=dir_a)
    assert r_swap.returncode != 0 and "RAN" not in r_swap.stdout, (r_swap.returncode, r_swap.stdout, r_swap.stderr)
    r_leak = e.boxed(f"import os; print('LEAKED' if os.path.exists({str(dir_a / 'secret.txt')!r}) else 'HIDDEN')")
    assert r_leak.stdout.strip() == "HIDDEN", (r_leak.stdout, r_leak.stderr)
    # Unapproved folder without TTY stops with exact allow-project command.
    unapp = e.dir / "unapproved proj"; unapp.mkdir()
    r_no = e.boxed("print('RAN')", cwd=unapp)
    assert r_no.returncode != 0 and "RAN" not in r_no.stdout, r_no
    assert f"bloodfw allow-project claude '{unapp}'" in r_no.stdout, r_no.stdout
    # Unapproved folder WITH a PTY: answer no -> refused; once -> runs, not saved; always -> runs and saved.
    def pty_prompt(answer):
        m, s = pty.openpty()
        p = subprocess.Popen([f"{e.bin}/bloodfw", "run", "claude", "/usr/bin/echo", "PTY_RAN"],
                             env=e.env, cwd=unapp, stdin=s, stdout=s, stderr=s, close_fds=True)
        os.close(s); out = bytearray(); sent = False; end = time.time() + 10
        while time.time() < end:
            rl, _, _ = select.select([m], [], [], 0.1)
            if rl:
                try:
                    chunk = os.read(m, 4096)
                    if not chunk: break
                    out.extend(chunk)
                except OSError: break
            if not sent and b"[N]o:" in out:
                os.write(m, (answer + "\n").encode()); sent = True
            if p.poll() is not None and not rl: break
        os.close(m); p.wait(timeout=5)
        return p.returncode, out.decode("utf-8", errors="replace")
    rc_n, out_n = pty_prompt("n"); assert rc_n != 0 and "PTY_RAN" not in out_n, (rc_n, out_n)
    rc_o, out_o = pty_prompt("o"); assert rc_o == 0 and "PTY_RAN" in out_o, (rc_o, out_o)
    assert str(unapp) not in e.cli("projects").stdout
    rc_a, out_a = pty_prompt("a"); assert rc_a == 0 and "PTY_RAN" in out_a, (rc_a, out_a)
    assert str(unapp) in e.cli("projects").stdout
    # Remove approval works.
    assert e.cli("remove-project", "claude", str(unapp)).returncode == 0
    assert str(unapp) not in e.cli("projects").stdout
    # Git worktree pointing outside approved folders emits a clear note with the missing gitdir.
    wt_git = e.dir / "main-repo/.git/worktrees/wt1"; wt_git.mkdir(parents=True)
    wt = e.dir / "wt1"; wt.mkdir(); (wt / ".git").write_text(f"gitdir: {wt_git}\n")
    assert e.cli("allow-project", "claude", str(wt)).returncode == 0
    r_wt = e.boxed("print('WT_OK')", cwd=wt)
    assert r_wt.returncode == 0 and "WT_OK" in r_wt.stdout and str(wt_git) in r_wt.stderr and "bloodfw allow-project claude" in r_wt.stderr, (r_wt.stdout, r_wt.stderr)


@test("core")
def test_box_setup_copies_safe_files_and_tool_folders(T):
    e = T.env()
    # Populate made-up real home with safe files, secret/login files, gitconfig, tool folder, and home-resident agent.
    (e.home / ".claude/skills/demo").mkdir(parents=True)
    (e.home / ".claude/CLAUDE.md").write_text("# my rules\n")
    (e.home / ".claude/settings.json").write_text('{"theme":"dark"}\n')
    (e.home / ".claude/skills/demo/SKILL.md").write_text("# skill\n")
    (e.home / ".claude/skills/demo/.env").write_text("SECRET=1\n")
    (e.home / ".claude/.credentials.json").write_text('{"oauth":"SECRET_OAUTH"}\n')
    (e.home / ".claude.json").write_text('{"oauthAccount":"SECRET_ACCT"}\n')
    (e.home / ".claude/settings.local.json").write_text('{"env":{"KEY":"SECRET"}}\n')
    (e.home / ".codex/skills/s1").mkdir(parents=True)
    (e.home / ".codex/AGENTS.md").write_text("# codex agents\n")
    (e.home / ".codex/config.toml").write_text('model = "o3"\n')
    (e.home / ".codex/auth.json").write_text('{"token":"SECRET_CODEX"}\n')
    (e.home / ".gitconfig").write_text("[credential]\n\thelper = store\n[user]\n\tname = Demo Dev\n\temail = demo@example.invalid\n\tsigningkey = SECRETKEY\n")
    cargo_bin = e.home / ".cargo/bin"; cargo_bin.mkdir(parents=True)
    tool = cargo_bin / "mytool"; tool.write_text("#!/bin/sh\necho TOOL_RAN\n"); tool.chmod(0o755)
    agent_dir = e.home / ".local/share/myagent"; agent_dir.mkdir(parents=True)
    agent_bin = agent_dir / "myclaude"; agent_bin.write_text("#!/bin/sh\necho AGENT_FROM_HOME_OK\n"); agent_bin.chmod(0o755)
    before_gc = (e.home / ".gitconfig").read_bytes()
    # Declining copies nothing.
    r_no = e.cli("box-setup", "claude", input="n\nn\n")
    assert r_no.returncode == 0, r_no
    priv_c = e.home / ".local/share/bloodfw/homes/claude"
    assert priv_c.is_dir() and not (priv_c / ".claude/CLAUDE.md").exists()
    # Accepting copies safe files and tool folders, leaves logins/keys out with a message, never alters real home.
    r_yes = e.cli("box-setup", "claude", input="y\ny\n")
    assert r_yes.returncode == 0 and ".credentials.json" in r_yes.stdout and ".claude.json" in r_yes.stdout, r_yes
    assert (priv_c / ".claude/CLAUDE.md").read_text() == "# my rules\n"
    assert (priv_c / ".claude/settings.json").read_text() == '{"theme":"dark"}\n'
    assert (priv_c / ".claude/skills/demo/SKILL.md").read_text() == "# skill\n"
    assert not (priv_c / ".claude/skills/demo/.env").exists()
    assert not (priv_c / ".claude/.credentials.json").exists() and not (priv_c / ".claude/settings.local.json").exists()
    # Claude's own file is made new, with the firewall's tools and nothing from the real one.
    assert list(json.loads((priv_c / ".claude.json").read_text())) == ["mcpServers"] and list(json.loads((priv_c / ".claude.json").read_text())["mcpServers"]) == ["blood-firewall"]
    gc = (priv_c / ".gitconfig").read_text()
    assert "Demo Dev" in gc and "demo@example.invalid" in gc and "SECRETKEY" not in gc and "credential" not in gc, gc
    assert (e.home / ".gitconfig").read_bytes() == before_gc
    # Codex box-setup skips auth.json.
    r_x = e.cli("box-setup", "codex", input="y\nn\n")
    assert r_x.returncode == 0 and "auth.json" in r_x.stdout, r_x
    priv_x = e.home / ".local/share/bloodfw/homes/codex"
    assert (priv_x / ".codex/AGENTS.md").read_text() == "# codex agents\n" and not (priv_x / ".codex/auth.json").exists()
    # Inside claude's box: shared tool runs read-only, and agent binary from real home runs read-only.
    r_tool = e.boxed(f"import subprocess, pathlib\nprint(subprocess.check_output(['mytool'], text=True).strip())\ntry: pathlib.Path({str(tool)!r}).write_text('x'); print('WRITABLE')\nexcept OSError: print('RO')")
    assert r_tool.stdout.splitlines() == ["TOOL_RAN", "RO"], (r_tool.stdout, r_tool.stderr)
    r_ag = e.cli("run", "claude", str(agent_bin))
    assert r_ag.returncode == 0 and r_ag.stdout.strip() == "AGENT_FROM_HOME_OK", (r_ag.returncode, r_ag.stdout, r_ag.stderr)


@test("core")
def test_box_terminal_pty_t3_attachments_and_door_readiness(T):
    e = T.env(); proj = e.dir / "proj"; proj.mkdir()
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    # 1. Terminal session via PTY: isatty, TERM/COLORTERM, input echo, SIGWINCH resize, SIGINT Ctrl+C.
    m, s = pty.openpty()
    fcntl.ioctl(m, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    inner = (
        "import os, signal, shutil, sys, time\n"
        "print(f'TTY={os.isatty(0)} TERM={os.environ.get(\"TERM\")} CT={os.environ.get(\"COLORTERM\")}', flush=True)\n"
        "w=[False]; i=[False]\n"
        "signal.signal(signal.SIGWINCH, lambda a,b: (w.__setitem__(0, True), print(f'RESIZE={shutil.get_terminal_size().columns}x{shutil.get_terminal_size().lines}', flush=True)))\n"
        "signal.signal(signal.SIGINT, lambda a,b: (i.__setitem__(0, True), print('GOT_SIGINT', flush=True)))\n"
        "print('READY', flush=True)\n"
        "print('ECHO=' + sys.stdin.readline().strip(), flush=True)\n"
        "t0 = time.monotonic()\n"
        "while time.monotonic() - t0 < 2.0 and not (w[0] and i[0]): time.sleep(0.05)\n"
        # Ctrl+C goes to the whole terminal group: the box and its door must still be there a second later.
        "time.sleep(1.0)\n"
        "import socket; socket.create_connection(('127.0.0.1', 18080), 2).close(); print('DOOR_OK', flush=True)\n"
        "print(f'DONE w={w[0]} i={i[0]}', flush=True)\n"
    )
    def preexec():
        os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    p = subprocess.Popen([f"{e.bin}/bloodfw", "run", "claude", PY, "-u", "-B", "-c", inner],
                         env={**e.env, "TERM": "xterm-256color", "COLORTERM": "truecolor"},
                         cwd=proj, stdin=s, stdout=s, stderr=s, close_fds=True, preexec_fn=preexec)
    os.close(s); out = bytearray(); sent_in = False; sent_sig = False; end = time.time() + 10
    while time.time() < end:
        rl, _, _ = select.select([m], [], [], 0.1)
        if rl:
            try:
                chunk = os.read(m, 4096)
                if not chunk: break
                out.extend(chunk)
            except OSError: break
        txt = out.decode("utf-8", errors="replace")
        if not sent_in and "READY" in txt: os.write(m, b"hi-term\n"); sent_in = True
        if sent_in and not sent_sig and "ECHO=hi-term" in txt:
            fcntl.ioctl(m, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
            time.sleep(0.15); os.write(m, b"\x03"); sent_sig = True
        if p.poll() is not None and not rl: break
    os.close(m); p.wait(timeout=5)
    txt = out.decode("utf-8", errors="replace")
    assert "TTY=True TERM=xterm-256color CT=truecolor" in txt and "ECHO=hi-term" in txt and "RESIZE=120x40" in txt and "GOT_SIGINT" in txt and "DOOR_OK" in txt and "DONE w=True i=True" in txt, (p.returncode, txt)
    # An agent that does not handle Ctrl+C or Ctrl+\\ still ends on it.
    # Ctrl+\\ kills it with SIGQUIT, so keep that stand-in non-dumpable to avoid a crash notification.
    stand_in = """
import ctypes, os, time
libc = ctypes.CDLL(None, use_errno=True)
assert libc.prctl(4, 0, 0, 0, 0) == 0, os.strerror(ctypes.get_errno())
print('READY', flush=True)
time.sleep(8)
"""
    for key, code in ((b"\x03", 130), (b"\x1c", 131)):
        m, s = pty.openpty()
        agent = ["/usr/bin/sh", "-c", "echo READY; exec sleep 8"] if key == b"\x03" else [PY, "-B", "-u", "-c", stand_in]
        p = subprocess.Popen([f"{e.bin}/bloodfw", "run", "claude", *agent],
                             env={**e.env, "TERM": "xterm-256color"}, cwd=proj, stdin=s, stdout=s, stderr=s, close_fds=True, preexec_fn=preexec)
        os.close(s); out = bytearray(); end = time.time() + 8
        while b"READY" not in out and time.time() < end:
            if select.select([m], [], [], 0.1)[0]: out.extend(os.read(m, 4096))
        time.sleep(0.2); os.write(m, key); end = time.time() + 3
        while p.poll() is None and time.time() < end: time.sleep(0.05)
        rc = p.poll()
        if rc is None: p.kill(); p.wait(timeout=5)
        os.close(m)
        assert rc == code, f"the agent did not end on its key: {key!r} gave {rc}, wanted {code}: {bytes(out)!r}"
    # 2. T3 Code launch without a terminal: T3CODE_* forwarded, attachments readable read-only, T3 secrets hidden.
    att = e.home / ".t3/userdata/attachments"; att.mkdir(parents=True); (att / "img.txt").write_text("attached-ok\n")
    sec = e.home / ".t3/userdata/secrets"; sec.mkdir(parents=True); (sec / "tok.txt").write_text("t3-secret\n")
    t3_code = f"""
import os, pathlib
assert os.environ.get("T3CODE_THREAD_ID") == "thr-42"
p = pathlib.Path({str(att / 'img.txt')!r})
assert p.read_text() == "attached-ok\\n"
try: p.write_text("x"); raise AssertionError("attachments writable")
except OSError: pass
assert not os.path.exists({str(sec / 'tok.txt')!r})
print("T3_OK")
"""
    r_t3 = e.boxed(t3_code, cwd=proj, T3CODE_THREAD_ID="thr-42")
    assert r_t3.returncode == 0 and r_t3.stdout.strip() == "T3_OK", (r_t3.returncode, r_t3.stdout, r_t3.stderr)
    # 3. Git works inside an approved project folder and door is immediately ready (no fixed sleep).
    r_git = e.cli("run", "claude", "/usr/bin/sh", "-c", "git init -q && git config user.name t && git config user.email t@t && echo hi > f && git add f && git commit -q -m init && echo GIT_OK", cwd=proj)
    assert r_git.returncode == 0 and r_git.stdout.strip() == "GIT_OK", (r_git.returncode, r_git.stdout, r_git.stderr)


@test("core")
def test_box_skips_omarchy_account_dispatcher(T):
    e = T.env()
    # Stand-in Omarchy account dispatcher dir AND a standalone script calling omarchy-agent-account-exec.
    om_dir = e.dir / "omarchy/agent-accounts/bin"; om_dir.mkdir(parents=True)
    other_dir = e.dir / "otherbin"; other_dir.mkdir()
    real_dir = e.dir / "realbin"; real_dir.mkdir()
    (om_dir / "codex").write_text("#!/bin/sh\nexec omarchy-agent-account-exec codex \"$@\"\n"); (om_dir / "codex").chmod(0o755)
    (other_dir / "claude").write_text("#!/bin/sh\nexec omarchy-agent-account-exec claude \"$@\"\n"); (other_dir / "claude").chmod(0o755)
    (real_dir / "codex").write_text("#!/bin/sh\necho REAL_CODEX_OK\n"); (real_dir / "codex").chmod(0o755)
    (real_dir / "claude").write_text("#!/bin/sh\necho REAL_CLAUDE_OK\n"); (real_dir / "claude").chmod(0o755)
    (e.home / ".local/bin").mkdir(parents=True); (e.home / ".local/bin/bloodfw").symlink_to(f"{e.bin}/bloodfw")
    path_env = f"{om_dir}:{other_dir}:{real_dir}:/usr/bin"
    # Wrappers skip both the omarchy/agent-accounts/bin dir and any script calling omarchy-agent-account-exec.
    rc = subprocess.run([str(ROOT / "jail/wrap/codex")], env={**e.env, "PATH": path_env}, cwd=e.home, capture_output=True, text=True, timeout=20)
    assert rc.returncode == 0 and rc.stdout.strip() == "REAL_CODEX_OK", (rc.returncode, rc.stdout, rc.stderr)
    rl = subprocess.run([str(ROOT / "jail/wrap/claude")], env={**e.env, "PATH": path_env}, cwd=e.home, capture_output=True, text=True, timeout=20)
    assert rl.returncode == 0 and rl.stdout.strip() == "REAL_CLAUDE_OK", (rl.returncode, rl.stdout, rl.stderr)
    # Direct bloodfw run with dispatcher path also resolves to the real binary behind it.
    rd = e.cli("run", "codex", str(om_dir / "codex"), PATH=path_env)
    assert rd.returncode == 0 and rd.stdout.strip() == "REAL_CODEX_OK", (rd.returncode, rd.stdout, rd.stderr)


@test("core")
def test_box_setup_links_secrets_tools_and_conversations(T):
    e = T.env()
    proj = e.dir / "myproj"; proj.mkdir()
    other_proj = e.dir / "otherproj"; other_proj.mkdir()
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    assert e.cli("allow-project", "codex", str(proj)).returncode == 0
    # Pre-create private home with loose 0755 permissions: box-setup AND run must tighten it to 0700.
    priv_c = e.home / ".local/share/bloodfw/homes/claude"; priv_c.mkdir(parents=True, mode=0o755); priv_c.chmod(0o755)
    # Symlinked skills dir -> ~/.agents/skills with an in-tree link, an out-of-tree link, and a .env file.
    agents_skills = e.home / ".agents/skills"; (agents_skills / "good").mkdir(parents=True)
    (agents_skills / "good/SKILL.md").write_text("# skill body\n")
    (agents_skills / "good/shared.md").write_text("shared\n")
    (agents_skills / "good/in-tree-link.md").symlink_to(agents_skills / "good/shared.md")
    (e.home / ".ssh").mkdir(mode=0o700); (e.home / ".ssh/id_test").write_text("SSH_PRIV_SECRET\n")
    (agents_skills / "good/escape-link").symlink_to(e.home / ".ssh/id_test")
    (agents_skills / "good/.env").write_text("DOTENV_SECRET=1\n")
    (e.home / ".claude").mkdir(parents=True)
    (e.home / ".claude/skills").symlink_to(agents_skills)
    (e.home / ".claude/CLAUDE.md").write_text("# claude rules\n")
    # Settings with a secret key in env block and a URL with embedded login: must be refused with key name, never value!
    (e.home / ".claude/settings.json").write_text('{"theme":"dark","env":{"MY_API_TOKEN":"TOPSECRET999"},"proxy":"https://alice:pw999@proxy.example.invalid/"}\n')
    # Symlinked AGENTS.md for codex.
    (e.home / ".agents/AGENTS.md").write_text("# linked agents\n")
    (e.home / ".codex").mkdir(parents=True)
    (e.home / ".codex/AGENTS.md").symlink_to(e.home / ".agents/AGENTS.md")
    # Cargo with credentials.toml (must offer ONLY ~/.cargo/bin, never ~/.cargo), poisoned ~/.bun/bin, and ~/.local/bin.
    (e.home / ".cargo/bin").mkdir(parents=True)
    (e.home / ".cargo/credentials.toml").write_text('[registry]\ntoken = "CARGO_TOK"\n')
    (e.home / ".cargo/bin/rtool").write_text("#!/bin/sh\necho RTOOL_OK\n"); (e.home / ".cargo/bin/rtool").chmod(0o755)
    (e.home / ".bun/bin").mkdir(parents=True); (e.home / ".bun/bin/auth.json").write_text("{}\n")
    (e.home / ".local/bin").mkdir(parents=True); (e.home / ".local/bin/x").write_text("#!/bin/sh\n")
    # Old conversations: one for approved proj, one for other_proj.
    slug_ok = str(proj).replace("/", "-").replace(".", "-")
    slug_no = str(other_proj).replace("/", "-").replace(".", "-")
    (e.home / ".claude/projects" / slug_ok).mkdir(parents=True); (e.home / ".claude/projects" / slug_ok / "c1.jsonl").write_text('{"type":"summary"}\n' + json.dumps({"message": {"cwd": str(other_proj)}, "cwd": str(proj)}) + "\n")
    # A sibling whose folder name only starts the same, and a conversation that does not say where it was.
    sib = e.home / ".claude/projects" / (slug_ok + "-other"); sib.mkdir(); (sib / "s.jsonl").write_text(json.dumps({"cwd": str(proj) + "-other"}) + "\n")
    (e.home / ".claude/projects" / slug_ok / "blank.jsonl").write_text('{"msg":"?"}\n')
    (e.home / ".claude/projects" / slug_no).mkdir(parents=True); (e.home / ".claude/projects" / slug_no / "c2.jsonl").write_text(json.dumps({"cwd": str(other_proj)}) + "\n")
    (e.home / ".codex/sessions/2026/12/30").mkdir(parents=True)
    (e.home / ".codex/sessions/2026/12/30/ok.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(proj)}}) + "\n")
    # A long one counts too.
    (e.home / ".codex/sessions/2026/12/30/long.jsonl").write_text(json.dumps({"payload": {"cwd": str(proj), "text": "x" * 300000}}) + "\n" + '{"a":"demo"}\n' * 9000)
    (e.home / ".codex/sessions/2026/12/30/no.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(other_proj)}}) + "\n")
    # Run claude box-setup: y (copy safe files), y (copy approved conversations), y (share safe tool folders).
    r = e.cli("box-setup", "claude", input="y\ny\ny\n")
    assert r.returncode == 0, r
    assert (priv_c.stat().st_mode & 0o777) == 0o700, oct(priv_c.stat().st_mode)
    # Symlink target shown, in-tree link copied, out-of-tree link & .env explicitly reported as left out.
    assert "~/.claude/skills/ ->" in r.stdout and str(agents_skills) in r.stdout, r.stdout
    assert (priv_c / ".claude/skills/good/SKILL.md").read_text() == "# skill body\n"
    assert (priv_c / ".claude/skills/good/in-tree-link.md").read_text() == "shared\n"
    assert not (priv_c / ".claude/skills/good/escape-link").exists() and "escape-link" in r.stdout, r.stdout
    assert not (priv_c / ".claude/skills/good/.env").exists() and ".env" in r.stdout, r.stdout
    # Secret settings left out with key name, never values.
    assert not (priv_c / ".claude/settings.json").exists()
    assert "MY_API_TOKEN" in r.stdout and "URL with embedded login" in r.stdout, r.stdout
    assert "TOPSECRET999" not in r.stdout and "pw999" not in r.stdout, r.stdout
    # Tool folders: ~/.cargo/bin offered, ~/.cargo (credentials), ~/.local/bin, and poisoned ~/.bun/bin left out with reasons.
    assert ".cargo/bin" in r.stdout and "~/.cargo (holds cargo credentials" in r.stdout, r.stdout
    assert "~/.local/bin" in r.stdout and ".bun/bin" in r.stdout, r.stdout
    tools_saved = (e.home / ".config/bloodfw/tools").read_text()
    assert f"{e.home}/.cargo/bin" in tools_saved and f"{e.home}/.bun/bin" not in tools_saved and f"{e.home}/.local/bin" not in tools_saved, tools_saved
    # Conversations: only approved project copied, warning & missing-conversation note printed.
    assert "old conversations can contain private things" in r.stdout and "not found" in r.stdout, r.stdout
    assert (priv_c / ".claude/projects" / slug_ok / "c1.jsonl").exists() and not (priv_c / ".claude/projects" / slug_no).exists()
    assert not (priv_c / ".claude/projects" / sib.name).exists() and not (priv_c / ".claude/projects" / slug_ok / "blank.jsonl").exists()
    assert "Found 1 old conversation(s)" in r.stdout and "2 from other projects left out, 1 that do not say" in r.stdout, r.stdout
    # Codex box-setup: symlinked AGENTS.md copied, only approved-project session copied.
    rx = e.cli("box-setup", "codex", input="y\ny\nn\n")
    priv_x = e.home / ".local/share/bloodfw/homes/codex"
    assert rx.returncode == 0 and "~/.codex/AGENTS.md ->" in rx.stdout, rx.stdout
    assert (priv_x / ".codex/AGENTS.md").read_text() == "# linked agents\n"
    assert (priv_x / ".codex/sessions/2026/12/30/ok.jsonl").exists() and (priv_x / ".codex/sessions/2026/12/30/long.jsonl").exists() and not (priv_x / ".codex/sessions/2026/12/30/no.jsonl").exists()
    # Inside claude's box: ~/.cargo/bin/rtool works, and ~/.cargo/credentials.toml is NOT visible!
    rb = e.boxed(f"import os, subprocess\nprint(subprocess.check_output(['rtool'], text=True).strip())\nprint(os.path.exists({str(e.home / '.cargo/credentials.toml')!r}))")
    assert rb.stdout.splitlines() == ["RTOOL_OK", "False"], (rb.stdout, rb.stderr)


@test("core")
def test_box_fd_pinning_extra_fds_and_partial_approvals(T):
    e = T.env()
    # Item 8: bin_dir and hidden folders in HOME (~/.anything and subdirs) are refused with move advice.
    hid = e.home / ".hidden-proj/sub"; hid.mkdir(parents=True)
    for bad in (str(e.bin), str(e.home / ".hidden-proj"), str(hid)):
        rb = e.cli("allow-project", "claude", bad)
        assert rb.returncode != 0 and "refused" in rb.stdout.lower(), (bad, rb)
    assert "move" in e.cli("allow-project", "claude", str(hid)).stdout.lower()
    # Item 7: bloodfw run tightens an existing 0755 private home to 0700.
    priv_c = e.home / ".local/share/bloodfw/homes/claude"; priv_c.mkdir(parents=True, mode=0o755); priv_c.chmod(0o755)
    # Item 9a: extra inherited file descriptor is closed before bwrap/agent starts.
    r_fd, w_fd = os.pipe()
    os.set_inheritable(r_fd, True); os.set_inheritable(w_fd, True)
    try:
        p = subprocess.run([f"{e.bin}/bloodfw", "run", "claude", PY, "-B", "-c",
                            "import os; print(sorted(int(x) for x in os.listdir('/proc/self/fd')))"],
                           env=e.env, cwd=e.home, pass_fds=(r_fd, w_fd), capture_output=True, text=True, timeout=20)
        assert p.returncode == 0, p
        fds = json.loads(p.stdout.strip())
        assert r_fd not in fds and w_fd not in fds and len(fds) <= 4, (r_fd, w_fd, fds)
    finally:
        os.close(r_fd); os.close(w_fd)
    assert (priv_c.stat().st_mode & 0o777) == 0o700, oct(priv_c.stat().st_mode)
    # Item 9b: prove --bind-fd mounts the opened inode even if the path is swapped to a symlink after open().
    dir_a = e.dir / "race-a"; dir_b = e.dir / "race-b"; dir_moved = e.dir / "race-a-moved"
    dir_a.mkdir(); dir_b.mkdir()
    (dir_a / "mark.txt").write_text("FROM_A\n"); (dir_b / "mark.txt").write_text("FROM_B\n")
    afd = os.open(str(dir_a), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    os.set_inheritable(afd, True)
    try:
        assert os.readlink(f"/proc/self/fd/{afd}") == str(dir_a)
        # Swap race-a to a symlink pointing to race-b AFTER opening!
        dir_a.rename(dir_moved); dir_a.symlink_to(dir_b)
        rb = subprocess.run(["/usr/bin/bwrap", "--unshare-user", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                             "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib", "/lib64", "--dev", "/dev", "--proc", "/proc",
                             "--bind-fd", str(afd), str(dir_a), "--", PY, "-B", "-c",
                             f"print(open({str(dir_a / 'mark.txt')!r}).read().strip())"],
                            pass_fds=(afd,), capture_output=True, text=True, timeout=10)
        assert rb.returncode == 0 and rb.stdout.strip() == "FROM_A", ("--bind-fd followed swapped symlink!", rb)
    finally:
        os.close(afd)
    # Item 10: cwd is approved, another approval (sibling/child) fails its check -> starts with passing ones and warns!
    p_ok = e.dir / "p-ok"; p_bad = e.dir / "p-bad"; p_decoy = e.dir / "p-decoy"
    p_ok.mkdir(); p_bad.mkdir(); p_decoy.mkdir()
    p_child = p_ok / "bad-child"; p_child.mkdir()
    (p_decoy / "secret.txt").write_text("nope\n")
    for d in (p_ok, p_bad, p_child):
        assert e.cli("allow-project", "claude", str(d)).returncode == 0
    p_bad.rmdir(); p_bad.symlink_to(p_decoy)
    p_child.rmdir(); p_child.symlink_to(p_decoy)
    r_part = e.boxed(f"import os; print(os.getcwd(), os.path.exists({str(p_bad / 'secret.txt')!r}))", cwd=p_ok)
    assert r_part.returncode == 0 and r_part.stdout.strip() == f"{p_ok} False", (r_part.returncode, r_part.stdout, r_part.stderr)
    assert "leaving out" in r_part.stderr and str(p_bad) in r_part.stderr and str(p_child) in r_part.stderr, r_part.stderr


class Lab:
    def __init__(self, work, bins):
        self.work, self.bins, self.envs = work, bins, []
        self.api, self.web, self.tracker = Server("45.10.10.1"), Server("45.10.10.2"), Server("45.10.10.3")
        self.lan, self.tail = Server("10.9.9.9"), Server("100.64.0.9")
        self.local, self.local2 = Server("127.0.0.1", 0), Server("127.0.0.1", 0)
        self.notes = []

    def env(self, rules=RULES, start=True, apps=("claude", "codex")):
        e = Env.__new__(Env); self.envs.append(e); e.procs = []; e.__init__(self.work, self.bins, rules, start, apps); return e


def inside(work, bins, only):
    kind, ref, f = next(t for t in TESTS if t[2].__name__ == only)
    name = only[5:].replace("_", " "); t = time.time(); T = None
    try: T = Lab(pathlib.Path(work), bins)
    except Exception as x: print(f"CANNOT RUN: {name}: the test network did not start: {x}"); return 2
    try:
        f(T); print(f"PASS  {name}  ({time.time() - t:.1f} s)")
        for note in T.notes: print(f"      {note}")
        return 0
    except AssertionError as x:
        why = str(x) or traceback.format_exc(limit=-1)
        print(f"FAIL  {name}{f'  [known gap {ref}]' if ref else ''}\n      {type(x).__name__}: {why.strip()[:500]}"); return 1
    except Exception as x: print(f"CANNOT RUN: {name}\n      {type(x).__name__}: {str(x)[:500]}"); return 2
    finally:
        for e in T.envs: e.stop()


@test("core")
def test_box_setup_never_writes_through_a_link(T):
    e = T.env(); (e.home / ".claude/skills/a").mkdir(parents=True)
    (e.home / ".claude/CLAUDE.md").write_text("new\n"); (e.home / ".claude/skills/a/SKILL.md").write_text("new\n")
    (e.home / ".gitconfig").write_text("[user]\nname = Demo\n")
    out = e.home / "notes"; priv = e.home / ".local/share/bloodfw/homes/claude"
    def fresh():
        if out.exists(): out.rename(e.dir / f"old{time.time_ns()}")
        if priv.exists(): priv.rename(e.dir / f"priv{time.time_ns()}")
        (out / "skills/a").mkdir(parents=True); priv.mkdir(parents=True)
        for f in ("CLAUDE.md", "skills/a/SKILL.md", "git", "own.json"): (out / f).write_text("mine\n")
    def same(): return all((out / f).read_text() == "mine\n" for f in ("CLAUDE.md", "skills/a/SKILL.md", "git", "own.json"))
    # Links the agent could leave in its own home: a folder, a folder further in, and single files.
    fresh(); (priv / ".claude").symlink_to(out)
    r = e.cli("box-setup", "claude", input="y\n"); assert same() and "left out" in r.stdout, r.stdout
    fresh(); (priv / ".claude").mkdir(); (priv / ".claude/skills").symlink_to(out / "skills")
    e.cli("box-setup", "claude", input="y\n"); assert same()
    fresh(); (priv / ".claude").mkdir(); (priv / ".claude/CLAUDE.md").symlink_to(out / "CLAUDE.md"); (priv / ".gitconfig").symlink_to(out / "git"); (priv / ".claude.json").symlink_to(out / "own.json")
    e.cli("box-setup", "claude", input="y\n"); assert same()
    assert (priv / ".claude/CLAUDE.md").read_text() == "new\n" and not (priv / ".claude/CLAUDE.md").is_symlink()
    # Control: without links everything arrives, and a program stays one.
    (e.home / ".claude/skills/a/run.sh").write_text("#!/bin/sh\n"); (e.home / ".claude/skills/a/run.sh").chmod(0o755)
    fresh(); e.cli("box-setup", "claude", input="y\n")
    assert (priv / ".claude/skills/a/SKILL.md").read_text() == "new\n" and os.access(priv / ".claude/skills/a/run.sh", os.X_OK)


@test("core")
def test_box_setup_finds_secrets_inside_files(T):
    e = T.env(); priv = e.home / ".local/share/bloodfw/homes"
    (e.home / ".codex").mkdir(); cfg = e.home / ".codex/config.toml"
    import tomllib
    commented = '[mcp_servers.blood-firewall] # existing\ncommand = "old"\n'
    quoted = '[x."secrets"]\nfirst = "fixture1"\n'
    bad = [quoted, commented, '[x.\'secrets\'] # test\nfirst = "fixture1"\n', '[invalid', '[mcp_servers.x]\nenv = { API_TOKEN = "fixture1" }\n', '[mcp_servers.x.env]\nAPI_TOKEN = "fixture1"\n', 'a = [ { password = "fixture1" } ]\n',
           '[x.http_headers]\nAuthorization = "fixture1"\n', '[mcp_servers.x]\nargs = ["--api-key", "fixture1"]\n', 'x.secret = "fixture1"\n']
    for idx, text in enumerate(bad):
        if idx: got.rename(got.with_name(f"previous-{idx}"))
        cfg.write_text(text); r = e.cli("box-setup", "codex", input="y\n")
        got = priv / "codex/.codex/config.toml"
        assert r.returncode == 0 and cfg.read_text() == text
        assert set(tomllib.loads(got.read_text())) == {"mcp_servers"}
        assert "left out" in r.stdout and "fixture1" not in r.stdout and "fixture1" not in got.read_text(), (text, r.stdout)
    cfg.write_text('model = "m"\n[projects."/srv/keys"]\ntrust = "yes"\n'); e.cli("box-setup", "codex", input="y\n")
    assert set(tomllib.loads(got.read_text())) == {"mcp_servers"}
    got.write_text(commented)
    e.cli("box-setup", "codex", input="y\n")
    assert got.read_text() == commented, "private config overwritten"
    got.rename(got.with_name("preserved"))
    got.symlink_to(cfg)
    r = e.cli("box-setup", "codex", input="y\n")
    assert got.is_symlink() and "Left unchanged" in r.stdout and "Added" not in r.stdout
    assert cfg.read_text().startswith('model = "m"')
    sk = e.home / ".claude/skills/demo"; sk.mkdir(parents=True)
    for name, text in {"private.ini": "[secrets]\nitem=fixture1", "private.yaml": "secrets:\n  item: fixture1", "parent.toml": '[x."secrets".prod]\nitem = "fixture1"', "escaped.toml": r'"\u0074oken" = "fixture1"', "comma.toml": '"token,x" = "fixture1"', "nested.toml": '[x.secrets]\nfirst = "fixture1"\n', "quoted.toml": quoted, "settings.json": '{"env":{"API_TOKEN":"fixture1"}}', "deep.json": '{"tokens":{"a":"fixture1"}}', "c.yaml": "db:\n  password: fixture1\n",
                       "NOTES.md": "use sk-" + "ant-fixture1fixture1", "SKILL.md": "Ask for the API token.", "package.json": '{"author":"demo","keywords":["a"]}'}.items(): (sk / name).write_text(text)
    r = e.cli("box-setup", "claude", input="y\n"); got = sorted(f.name for f in (priv / "claude/.claude/skills/demo").iterdir())
    assert "nested.toml" not in got, "secret table copied"
    assert "quoted.toml" not in got, "quoted table copied"
    assert got == ["SKILL.md", "package.json"] and "fixture1" not in r.stdout, (got, r.stdout)
    for n in ("settings.json", "deep.json", "c.yaml", "NOTES.md"): assert n in r.stdout, r.stdout


@test("core")
def test_projects_follow_links_and_removal_removes(T):
    # The firewall's settings kept in a dotfiles folder: that folder, and one around it, cannot be approved.
    e = T.env(start=False); dots = e.home / "dotfiles"; dots.mkdir(); real = dots / "bloodfw"
    e.rules.parent.rename(real); e.rules.parent.symlink_to(real, target_is_directory=True)
    for d in (real, dots):
        r = e.cli("allow-project", "claude", str(d)); assert r.returncode == 1 and "links to" in r.stdout, r.stdout
    assert "claude" not in (e.cli("projects").stdout.split("folders")[-1])
    # A single linked rules file, and a shell startup file.
    f = T.env(start=False); keep = f.home / "conf"; keep.mkdir(); f.rules.rename(keep / "rules"); f.rules.symlink_to(keep / "rules")
    assert f.cli("allow-project", "claude", str(keep)).returncode == 1
    sh = f.home / "shell"; sh.mkdir(); (sh / "rc").write_text(""); (f.home / ".bashrc").symlink_to(sh / "rc")
    assert f.cli("allow-project", "claude", str(sh)).returncode == 1
    gh = f.home / ".config/gh"; gh.mkdir()
    linked = f.home / "github-settings"; linked.mkdir()
    (linked / "hosts.yml").write_text("github.com: {}")
    (gh / "hosts.yml").symlink_to(linked / "hosts.yml")
    assert f.cli("allow-project", "codex", str(linked)).returncode == 1
    # Removing works by the saved name, also when a link stands there now.
    g = T.env(); a, b = g.dir / "p", g.dir / "q"; a.mkdir(); b.mkdir()
    assert g.cli("allow-project", "claude", str(a)).returncode == 0
    a.rename(g.dir / "backup"); a.symlink_to(b)
    r = g.cli("remove-project", "claude", str(a) + "/"); assert r.returncode == 0 and "Removed" in r.stdout, r.stdout
    assert str(a) not in g.cli("projects").stdout
    r = g.cli("remove-project", "claude", str(b)); assert r.returncode == 1 and "nothing changed" in r.stdout, r.stdout
    # By a relative name, and through a link to an approved folder.
    assert g.cli("allow-project", "claude", str(b)).returncode == 0
    assert g.cli("remove-project", "claude", "../q/.", cwd=g.home).returncode == 0 and str(b) not in g.cli("projects").stdout
    assert g.cli("allow-project", "claude", str(b)).returncode == 0 and g.cli("remove-project", "claude", str(a)).returncode == 0
    assert str(b) not in g.cli("projects").stdout


@test("core")
def test_box_nested_approval_order(T):
    e = T.env()
    for inner_first in (False, True):
        for sub in ("sub", "x/sub"):
            proj = e.home / "work" / f"demo-{inner_first}-{len(sub)}"
            inner = proj / sub
            inner.mkdir(parents=True)
            for folder in ((inner, proj) if inner_first else (proj, inner)):
                assert e.cli("allow-project", "claude", str(folder)).returncode == 0
            agent = inner / "agent"
            agent.write_text('#!/bin/sh\ntest ! -w "$0" && echo pinned\nmv "$1" moved 2>/dev/null || echo stayed\necho yes > data && echo writable\n')
            agent.chmod(0o755)
            for parent in dict.fromkeys((sub.split("/")[0], sub)):
                r = e.cli("run", "claude", f"./{sub}/agent", parent, cwd=proj)
                assert r.stdout.split() == ["pinned", "stayed", "writable"] and agent.exists(), ("nested approval", inner_first, sub, parent, r.stdout, r.stderr)


@test("core")
def test_box_venv_launch(T):
    e = T.env()
    proj = e.home / "work/demo"
    proj.mkdir(parents=True)
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    venv = proj / ".venv"
    subprocess.run(["/usr/bin/python3", "-m", "venv", "--without-pip", str(venv)], check=True)
    site = next(venv.glob("lib/python*/site-packages"))
    (site / "fixture_pkg.py").write_text("value = 42")
    for cmd in ("./.venv/bin/python", ".venv/bin/python", str(venv / "bin/python"), "python"):
        r = e.cli("run", "claude", cmd, "-c", "import sys, fixture_pkg; print(sys.prefix, fixture_pkg.value)", cwd=proj, PATH=".venv/bin:/usr/bin")
        assert r.stdout.strip() == f"{venv} 42", ("venv prefix", cmd, r.stdout, r.stderr)


@test("core")
def test_box_program_errors(T):
    e = T.env()
    proj = e.home / "work/demo"
    proj.mkdir(parents=True)
    assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    agent = proj / "agent"
    agent.write_text("#!/bin/sh\necho started\n")
    agent.chmod(0o755)
    os.link(agent, proj / "alias")
    r = e.cli("run", "claude", "./agent", cwd=proj)
    assert r.returncode != 0 and "started" not in r.stdout, "hard-linked program started"
    r = e.cli("run", "claude", "no-such-bloodfw-program", cwd=proj)
    assert r.returncode != 0 and "no-such-bloodfw-program" in r.stderr, (r.stdout, r.stderr)


@test("core")
def test_box_agent_program_is_read_only_and_keys_stay_apart(T):
    e = T.env(); proj = e.home / "work/demo"; proj.mkdir(parents=True); assert e.cli("allow-project", "claude", str(proj)).returncode == 0
    agent = proj / "agent"; agent.write_text('#!/bin/sh\ntest -w "$0" && echo writable || echo ro\necho x > "$0" || echo kept\nrm -f "$0" 2>/dev/null; test -e "$0" && echo there\necho hi > other && echo project-ok\n'); agent.chmod(0o755)
    text = agent.read_bytes(); r = e.cli("run", "claude", str(agent), cwd=proj)
    assert r.stdout.split() == ["ro", "kept", "there", "project-ok"] and agent.read_bytes() == text, (r.stdout, r.stderr)
    (proj / "sub").mkdir()
    (proj / "alias").symlink_to("agent")
    for name in ("./agent", "sub/../agent", "./alias", "agent"):
        r = e.cli("run", "claude", name, cwd=proj, PATH=f"{proj}:/usr/bin")
        assert r.stdout.split() == ["ro", "kept", "there", "project-ok"] and agent.read_bytes() == text, (name, r.stdout, r.stderr)
    assert str((proj / "alias").readlink()) == "agent"
    r = e.cli("run", "claude", "agent", cwd=proj, PATH=".:/usr/bin")
    assert r.stdout.split() == ["ro", "kept", "there", "project-ok"], (r.stdout, r.stderr)
    (proj / "sub/deeper").mkdir()
    (proj / "dirlink").symlink_to("sub/deeper")
    nested = proj / "sub/agent"
    nested.write_text("#!/bin/sh\ntest ! -w \"$0\" && echo pinned\nmv sub renamed 2>/dev/null || echo stayed\n")
    nested.chmod(0o755)
    r = e.cli("run", "claude", "./dirlink/../agent", cwd=proj)
    assert r.stdout.split() == ["pinned", "stayed"] and nested.exists(), (r.stdout, r.stderr)
    (proj / "broken").symlink_to("missing")
    (proj / "outside").symlink_to(proj.parent / "external")
    (proj.parent / "external").write_bytes(text)
    (proj.parent / "external").chmod(0o755)
    for name in ("./missing", "./broken", "./sub", "./outside", "../external"):
        r = e.cli("run", "claude", name, cwd=proj)
        assert r.returncode != 0 and "bloodfw:" in r.stdout + r.stderr, (name, r.stdout, r.stderr)
    keys = {"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "o", "GEMINI_API_KEY": "g", "XAI_API_KEY": "x", "CURSOR_API_KEY": "c", "T3CODE_THREAD_ID": "t"}
    look = f"import os; print(' '.join(sorted(k for k in {list(keys)!r} if k in os.environ)))"
    got = e.boxed(look, **keys).stdout.split(); assert got == ["ANTHROPIC_API_KEY", "T3CODE_THREAD_ID"], f"variables in the box: {got}"
    got = e.boxed(look, app="codex", **keys).stdout.split(); assert got == ["OPENAI_API_KEY", "T3CODE_THREAD_ID"], f"variables in the box: {got}"
    # The starter's own memory does not give them away either.
    r = e.boxed("import glob\nfor f in glob.glob('/proc/[0-9]*/environ'):\n  try: d = open(f, 'rb').read()\n  except OSError: continue\n  print('LEAK' if b'OPENAI_API_KEY' in d else 'clean')", **keys)
    assert "LEAK" not in r.stdout and "clean" in r.stdout, r.stdout


@test("core")
def test_broken_hello_insides_are_refused(T):
    good = hs_hello("web.good.test")
    def ext(ty, body): return struct.pack(">HH", ty, len(body)) + body
    def hello_with(extra, comp=b"\x01\x00"):
        name = b"web.good.test"; sni = struct.pack(">H", len(name) + 3) + b"\0" + struct.pack(">H", len(name)) + name
        exts = ext(0, sni) + extra
        body = b"\x03\x03" + b"r" * 32 + b"\0" + struct.pack(">H", 2) + b"\x13\x01" + comp + struct.pack(">H", len(exts)) + exts
        return b"\x01" + struct.pack(">I", len(body))[1:] + body
    v13, u16 = ext(43, b"\x02\x03\x04"), lambda *v: struct.pack(f">H{len(v)}H", 2 * len(v), *v)
    share = struct.pack(">HH", 29, 32) + b"k" * 32; shares = struct.pack(">H", 5 + len(share)) + b"\x0a\x0a\0\x01\0" + share
    psk = struct.pack(">H", 4 + 6) + struct.pack(">H", 4) + b"tick" + b"\0" * 4 + struct.pack(">H", 33) + b"\x20" + b"b" * 32
    fine = [good, hello_with(v13), hello_with(b""), hello_with(b"", b"\x02\x01\x00"),
            hello_with(v13 + ext(10, u16(0x0a0a, 29, 23)) + ext(13, u16(0x403, 0x804)) + ext(11, b"\x01\0") + ext(16, b"\0\x0c\x02h2\x08http/1.1") + ext(5, b"\x01\0\0\0\0")
                       + ext(18, b"") + ext(23, b"") + ext(35, b"") + ext(45, b"\x01\x01") + ext(51, shares) + ext(27, b"\x02\0\x02") + ext(65281, b"\0") + ext(0x1a1a, b"\0") + ext(21, b"\0" * 9) + ext(41, psk))]
    bad = [hello_with(v13, b"\x01\x01"), hello_with(v13, b"\x02\x01\x00"), hello_with(ext(43, b"\x07\x03\x04")), hello_with(ext(43, b"\x03\x03\x04\x03")), hello_with(ext(43, b"")),
           hello_with(v13 + ext(10, b"\0\x03\0\x1d\0")), hello_with(v13 + ext(13, b"\0\0")), hello_with(v13 + ext(16, b"\0\x03\x05h2")), hello_with(v13 + ext(51, struct.pack(">H", 9) + share)),
           hello_with(v13 + ext(23, b"x")), hello_with(v13 + ext(21, b"\0x")), hello_with(v13 + ext(65281, b"\x05")), hello_with(v13 + ext(41, psk) + ext(23, b"")), hello_with(v13 + ext(41, psk[:-1])), hello_with(v13 + ext(5, b"\x01\0\x09\0\0"))]
    for mode in ("shield", "strict"):
        e = T.env(f"mode * {mode}\nallow claude web.good.test\ndeny * tracker.bad.test\n")
        for i, hs in enumerate(fine):
            st, c = e.connect("web.good.test:4443"); assert st == 200 and e.say(c, records(hs) + b"END").startswith(b"got "), (mode, i); c.close()
        for i, hs in enumerate(bad):
            try: cut(e, "web.good.test", T.web, records(hs) + b"END", "bad-tls")
            except AssertionError as x: raise AssertionError(f"{mode}, broken hello {i}: {x}")


@test("core")
def test_a_private_service_cannot_push_past_512_kb(T):
    e = T.env("mode * shield\nallow claude 10.9.9.9 8446\ndeny * tracker.bad.test\n"); ls = listener("10.9.9.9", 8446); held = []; n = 12
    whole = records(hs_hello("api.good.test", 65536), 1); time.sleep(1.2); base = gate_kb(e); worst = 0
    for _ in range(n):
        st, c = e.connect("10.9.9.9:8446"); assert st == 200
        u, _ = ls.accept(); held.append((c, u)); c.sendall(whole[:-6])
    def look():
        nonlocal worst
        time.sleep(0.6); worst = max(worst, (gate_kb(e) - base) // n)
    look()
    for c, u in held:
        u.setblocking(False)
        try:
            while True: u.send(b"0" * 65536)
        except BlockingIOError: pass
    look()
    # The hello never matches the address, so finish some as plain bytes: the held part must still arrive or be closed.
    for c, u in held: c.sendall(whole[-6:])
    look(); T.notes.append(f"memory: at most {worst} KB per connection with a held hello and a pushing server")
    assert worst <= 512, worst
    for c, u in held: c.close(); u.close()
    ls.close()


@test("core")
def test_broken_targets_get_400(T):
    e = T.env()
    for t in ('a"b.test:443', "a..b.test:443", ".good.test:443", "a_b!.test:443", "x" * 64 + ".test:443"):
        assert e.connect(t)[0] == 400, t
    assert e.connect("web.good.test:4443")[0] == 200 and e.connect("tracker.bad.test:443")[0] == 403


@test("core")
def test_status_is_honest_about_a_gate_that_says_nothing(T):
    # Like an older gate during an update: it runs and lets traffic through, but publishes no state.
    e = T.env("mode * off\ndeny * tracker.bad.test\n"); d = e.run / "bloodfw"
    for f in (d / "state.json", d / "view/claude/state.json"): f.unlink(missing_ok=True); f.mkdir()
    time.sleep(1.2); assert e.fetch("web.good.test")[1].startswith(b"got ")
    r, out, box = e.cli("status"), ask_mcp(e, "firewall_status"), ask_mcp(e, "firewall_status", BLOODFW_APP="claude")
    for t in (r.stdout, out, box): assert "does not say what it does" in t and "NOT running" not in t and "no internet" not in t and "cannot reach" not in t, t
    assert r.returncode == 1
    e.stop(); time.sleep(6)
    for t in (e.cli("status").stdout, ask_mcp(e, "firewall_status")): assert "NOT running" in t, t
    # Broken rules: the default that is shown is the one in force.
    f = T.env("mode * off\ndeny * tracker.bad.test\n"); f.rules.write_text("broken\n")
    until("the gate noticed", lambda: not state(f)["rules"]["ok"])
    for t in (f.cli("status").stdout, ask_mcp(f, "firewall_status")): assert "default mode: off" in t and "shield" not in t, t


@test("core")
def test_box_has_the_firewall_tools_ready(T):
    e = T.env(); (e.home / ".codex").mkdir()
    (e.home / ".codex/config.toml").write_text('model = "m"\n[mcp_servers.blood-firewall] # existing\ncommand = "/nowhere/bloodfw-mcp"\nargs = []\n[mcp_servers.other]\ncommand = "o"\n')
    for app in ("claude", "codex"):
        for _ in range(2): assert e.cli("box-setup", app, input="y\n").returncode == 0
    got = e.boxed("""import json, os, pathlib, subprocess, tomllib
h = pathlib.Path.home()
s = json.loads((h / '.claude.json').read_text())['mcpServers']['blood-firewall']
ask = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'firewall_status', 'arguments': {}}}) + chr(10)
print(subprocess.run([s['command'], *s['args']], input=ask, env=s['env'], capture_output=True, text=True).stdout)""")
    assert "gate running" in got.stdout and "claude" in got.stdout, (got.stdout, got.stderr)
    got = e.boxed("""import json, pathlib, subprocess, tomllib
c = tomllib.loads((pathlib.Path.home() / '.codex/config.toml').read_text()); s = c['mcp_servers']['blood-firewall']
assert set(c) == {'mcp_servers'} and set(c['mcp_servers']) == {'blood-firewall'}
ask = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'firewall_status', 'arguments': {}}}) + chr(10)
print(subprocess.run([s['command'], *s['args']], input=ask, env=s['env'], capture_output=True, text=True).stdout)""", app="codex")
    assert "gate running" in got.stdout and "codex" in got.stdout, (got.stdout, got.stderr)
    # A login made since then stays.
    priv = e.home / ".local/share/bloodfw/homes/claude/.claude.json"; priv.write_text('{"oauthAccount":{"x":1},"projects":{"/p":{"mcpServers":{}}}}')
    e.cli("box-setup", "claude", input="n\n"); d = json.loads(priv.read_text()); assert d["oauthAccount"] == {"x": 1} and "blood-firewall" in d["mcpServers"]


@test("core")
def test_login_revocation_overlaps(T):
    e = T.env("no-blocklist\n", start=False)
    def edit(action, *scopes):
        return e.cli(action + "-login", "codex", "github.com", *scopes)
    for broad, narrow in [((), "repo:demo/project"), (("repo:demo/*",), "repo:demo/project"),
                          ((), "repo:demo/*"), (("repo:demo/project",), "repo:demo/*")]:
        assert edit("allow", *broad).returncode == 0
        assert edit("allow", narrow).returncode == 0
        for _ in range(2):
            r = edit("remove", narrow)
            assert r.returncode == 1 and "still" in r.stdout and "remove-login codex github.com" in r.stdout, r
            assert e.cli("--login-check", "codex", "demo/project").returncode == 0
        assert edit("remove").returncode == 0
        assert e.cli("--login-check", "codex", "demo/project").returncode != 0


@test("core")
def test_github_login_door(T):
    e = T.env("mode * shield\ndeny * tracker.bad.test\n")
    scope = "repo:demo/project"
    assert e.cli("allow-login", "codex", "github.com", scope).returncode == 0
    assert e.cli("allow-login", "codex", "github.com", "repo:demo/../other").returncode != 0
    assert e.cli("allow-login", "codex", "evil.test").returncode != 0
    assert e.cli("allow-login", "codex", "github.com", scope).returncode == 0
    assert e.rules.read_text().count("token codex github.com repo:demo/project") == 1
    def check(app, repo):
        return e.cli("--login-check", app, repo).returncode == 0
    assert check("codex", "demo/project")
    assert not check("claude", "demo/project") and not check("codex", "demo/project2")
    import base64, http.server, runpy, ssl
    from unittest.mock import patch
    # Real Git smart HTTP over a local TLS endpoint in the sealed network.
    key, cert = e.dir / "key", e.dir / "cert"
    subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "ec", "-pkeyopt",
                    "ec_paramgen_curve:prime256v1", "-subj", "/CN=github.com", "-addext",
                    "subjectAltName=DNS:github.com,DNS:api.github.com", "-keyout", key, "-out", cert],
                   env=dict(e.env, OPENSSL_CONF="/dev/null"), check=True, capture_output=True)
    token = os.urandom(24).hex()
    auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
    fake = e.dir / "gh"
    fake.write_text(f"#!/bin/sh\necho {token}\n")
    fake.chmod(0o700)
    repo = e.dir / "demo/project.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", repo], env=e.env, check=True, capture_output=True)
    class Backend(http.server.BaseHTTPRequestHandler):
        attack = ""
        def log_message(self, *args): pass
        def do_GET(self):
            if self.headers.get("Host") == "api.github.com":
                if self.headers.get("Authorization") != "Bearer " + token:
                    self.send_error(403); return
                if self.command == "GET" and self.path == "/repos/demo/project/git/ref/tags/v1":
                    data = b'{"object":{"type":"commit","sha":"' + b"a"*40 + b'"}}'
                    status = 200
                elif self.command == "POST" and self.path == "/repos/demo/project/releases":
                    import json
                    request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    if request != dict(tag_name="v1", target_commitish="a"*40, generate_release_notes=True):
                        self.send_error(400); return
                    data = b'{"tag_name":"v1","draft":false}'
                    status = 201
                else:
                    self.send_error(404); return
                self.send_response(302 if self.attack else status)
                self.send_header("Location", "https://evil.test/" + token)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if self.headers.get("Authorization") != "Basic " + auth:
                self.send_error(403); return
            path, _, query = self.path.partition("?")
            env = dict(e.env, GIT_PROJECT_ROOT=str(e.dir), GIT_HTTP_EXPORT_ALL="1", REMOTE_USER="test",
                       REQUEST_METHOD=self.command, PATH_INFO=path, QUERY_STRING=query,
                       CONTENT_TYPE=self.headers.get("Content-Type", ""), CONTENT_LENGTH=self.headers.get("Content-Length", "0"))
            data = self.rfile.read(int(env["CONTENT_LENGTH"]))
            result = subprocess.run(["git", "http-backend"], input=data, env=env, capture_output=True, check=True)
            head, body = result.stdout.split(b"\r\n\r\n", 1)
            self.send_response(302 if self.attack == "redirect" else 200)
            self.send_header("Location", "https://evil.test/" + token)
            self.send_header("Content-Length", str(len(token) if self.attack else len(body)))
            for line in head.decode().splitlines():
                if line.lower().startswith("content-type:"): self.send_header("Content-Type", line.split(": ", 1)[1])
            self.end_headers()
            self.wfile.write(body if not self.attack else token.encode())
        do_POST = do_GET
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Backend, bind_and_activate=False)
    server.socket.close()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    server.socket = tls.wrap_socket(listener("45.10.10.99", 443), server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    audit = e.dir / "logins.log"
    mod = runpy.run_path(str(ROOT / "app/bloodfw-login"))
    # Reflections spanning TLS reads must be caught before even a prefix is released.
    import io
    reflected = io.BytesIO(b"x" * ((256 << 10) - 8) + token.encode())
    chunks = mod["filtered_chunks"](reflected, (token.encode(), auth.encode()))
    assert next(chunks).strip(b"x") == b""
    try:
        next(chunks)
        raise AssertionError("reflected credential passed the filter")
    except OSError:
        pass
    mod["approved"].__globals__.update(CLI=str(e.bin) + "/bloodfw", GH=str(fake))
    door = mod["Server"](e.run / "bloodfw", "codex", audit, ssl.create_default_context(cafile=cert))
    with patch.dict(os.environ, e.env):
        threading.Thread(target=door.serve_forever, daemon=True).start()
        url = "https://github.com/demo/project.git"
        def git(*args, app="codex"):
            return e.cli("run", app, "/usr/bin/git", *args)
        def ok(*args):
            r = git(*args)
            assert r.returncode == 0, (args, r.stdout, r.stderr)
            return r.stdout
        def release():
            request = e.boxed("""import http.client
c = http.client.HTTPConnection("127.0.0.1", 18081, timeout=10)
c.request("POST", "/github.com/demo/project/releases/v1/" + "a"*40, b"")
response = c.getresponse()
print(response.status, response.read().decode().strip())
""", app="codex")
            assert request.returncode == 0, request.stderr
            assert token not in request.stdout + request.stderr
            return request.stdout.strip()
        with patch.dict(mod["publish"].__globals__, ZENITY="/usr/bin/true"):
            Backend.attack = "redirect"
            assert release().startswith("502 ")
            Backend.attack = ""
            assert release() == "201 https://github.com/demo/project/releases/tag/v1"
        with patch.dict(mod["publish"].__globals__, ZENITY="/usr/bin/false"):
            assert release().startswith("403 ")
        ok("ls-remote", url)
        assert git("ls-remote", url, app="claude").returncode != 0
        ok("init", "-b", "main", "client")
        assert e.boxed("import os; open('client/file','wb').write(os.urandom(16 << 20))", app="codex").returncode == 0
        ok("-C", "client", "add", "file")
        ok("-C", "client", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "test")
        ok("-C", "client", "push", url, "main")
        assert "refs/heads/main" in ok("ls-remote", url)
        assert git("-C", "client", "push", url + "x", "main").returncode != 0
        # Paired clones of the same private repository, with the same CA and backend.
        import statistics
        times = {True: [], False: []}
        for index in range(11):
            for boxed in ([False, True] if index % 2 == 0 else [True, False]):
                start = time.monotonic()
                if boxed:
                    ok("clone", "-q", url, f"clone{index}")
                else:
                    direct = subprocess.run(["git", "-c", "http.extraHeader=Authorization: Basic " + auth,
                                             "clone", "-q", url, str(e.dir / f"direct{index}")],
                                            env=dict(e.env, GIT_SSL_CAINFO=str(cert)), capture_output=True)
                    assert direct.returncode == 0, direct.stderr
                times[boxed].append(time.monotonic() - start)
        ratio = statistics.median(times[False]) / statistics.median(times[True])
        T.notes.append(f"Git clone: {ratio:.1%} of direct HTTPS")
        assert ratio >= .90, (ratio, times)
        for attack in ("redirect", "reflect"):
            Backend.attack = attack
            r = git("ls-remote", url)
            assert r.returncode != 0 and token not in r.stderr + r.stdout
        Backend.attack = ""
        def refusal(c):
            # Read the complete refusal so the server can finish its write.
            with c.makefile("rb") as stream:
                head, data = stream.read().split(b"\r\n\r\n", 1)
            assert data in (b"Invalid Git request\n", b"GitHub login not approved for this app and repository\n")
            assert f"Content-Length: {len(data)}".encode() in head
            return head.split()[1]
        for path in ("demo/other.git/git-receive-pack", "demo/project/../other/git-upload-pack",
                     "demo/project%2fother/git-upload-pack", "demo/project/archive/main.tar.gz"):
            with socket.socket(socket.AF_UNIX) as c:
                c.connect(door.server_address)
                c.sendall(f"POST /github.com/{path} HTTP/1.1\r\nHost: 127.0.0.1:18081\r\nContent-Length: 0\r\n\r\n".encode())
                assert refusal(c) in (b"400", b"403")
        assert e.cli("run", "codex", "/opt/bloodfw/bloodfw", "allow-login", "codex", "github.com").returncode != 0
        probe = e.boxed("""import pathlib,os
for path in ['/proc/self/environ', '/etc/gitconfig']:
    print(pathlib.Path(path).read_bytes())
assert not os.access('/etc/gitconfig', os.W_OK)
assert not pathlib.Path.home().joinpath('.config/gh').exists()
""", app="codex")
        assert probe.returncode == 0, probe.stderr
        for path in (e.home / ".local/share/bloodfw/homes/codex").rglob("*"):
            if path.is_file():
                contents = path.read_bytes()
                assert token.encode() not in contents and auth.encode() not in contents, path
        logs = probe.stdout + e.logf.read_text() + audit.read_text()
        assert token not in logs and auth not in logs and "github.com demo/project POST allow" in logs
        saved = e.rules.read_text()
        for broken in ("broken rule\n", saved + "mode codex offline\n", saved + "deny codex github.com\n"):
            e.rules.write_text(broken)
            assert not check("codex", "demo/project")
        e.rules.write_text(saved)
        assert e.cli("remove-login", "codex", "github.com", scope).returncode == 0
        with socket.socket(socket.AF_UNIX) as c:
            c.connect(door.server_address)
            c.sendall(b"GET /github.com/demo/project/info/refs?service=git-upload-pack HTTP/1.1\r\nHost: 127.0.0.1:18081\r\n\r\n")
            assert refusal(c) == b"403"
        door.shutdown()
        door.server_close()
        e.rules.write_text(saved)
        assert git("ls-remote", url).returncode != 0
        e.rules.write_text("no-blocklist\n")
    assert not check("codex", "demo/project")


@test("core")
def test_box_runs_real_tools_and_starts_fast(T):
    e = T.env(); proj = e.dir / "proj"; proj.mkdir()
    for a in ("claude", "codex"): assert e.cli("allow-project", a, str(proj)).returncode == 0
    if os.path.exists("/usr/bin/npm"):
        r = e.cli("run", "claude", "/usr/bin/sh", "-c", "npm init -y >/dev/null && npm pkg get name && node -e 'console.log(6*7)'", cwd=proj)
        assert r.returncode == 0 and "42" in r.stdout and (proj / "package.json").exists(), (r.stdout, r.stderr)
    else: T.notes.append("npm is not installed here: not tried")
    if os.path.exists("/usr/bin/codex"):
        r = e.cli("run", "codex", "/usr/bin/codex", "sandbox", "--", "/usr/bin/echo", "SANDBOX_OK", cwd=proj)
        assert r.returncode == 0 and "SANDBOX_OK" in r.stdout, (r.stdout, r.stderr)
    else: T.notes.append("codex is not installed here: codex sandbox not tried")
    # 0.7.1 always slept 200 ms before the agent. The best of eight says what a start costs on a busy computer too.
    took = []
    for _ in range(8):
        t = time.monotonic(); assert e.cli("run", "claude", "/usr/bin/true").returncode == 0; took.append(time.monotonic() - t)
    T.notes.append(f"start: {min(took) * 1000:.0f} ms at best, 8 tries"); assert min(took) < 0.15, took


def main(a):
    if a[:1] == ["--network"]: return network(a[1:])
    inner = a[:1] == ["--inside"]; work = a[1] if inner else None; rest = a[2:] if inner else a
    bins, which, word, only, jobs, i = None, "all", "", "", 6, 0
    while i < len(rest):
        if rest[i] == "--bin" and i + 1 < len(rest): bins = rest[i + 1]; i += 2
        elif rest[i] == "-k" and i + 1 < len(rest): word = rest[i + 1].replace(" ", "_"); i += 2
        elif rest[i] == "--only" and i + 1 < len(rest): only = rest[i + 1]; i += 2
        elif rest[i] == "--jobs" and i + 1 < len(rest) and rest[i + 1].isdigit() and int(rest[i + 1]): jobs = int(rest[i + 1]); i += 2
        elif rest[i] in ("core", "gaps", "all"): which = rest[i]; i += 1
        else: print(__doc__); return 2
    if not bins: print(__doc__); return 2
    bins = str(pathlib.Path(bins).resolve()); need = [b for b in ("bloodfw", "bloodfw-gate", "bloodfw-mcp") if not os.access(f"{bins}/{b}", os.X_OK)]
    if need: print(f"CANNOT RUN: missing programs in {bins}: {', '.join(need)}"); return 2
    return inside(work, bins, only) if inner else outer(bins, which, word, jobs)


if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
