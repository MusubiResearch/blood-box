#!/usr/bin/env python3
"""Plants known bugs in copies of the code and checks that the end-to-end suite catches each one.

    tests/planted.py [--jobs N]

Exit: 0 every bug was caught, 1 one was missed, 2 a plant could not be tried.
"""
import concurrent.futures, os, pathlib, shutil, subprocess, sys, tempfile
PY = "/usr/bin/python3"
ROOT = pathlib.Path(__file__).resolve().parent.parent
# name, file, exact text to replace (must occur once), replacement, test, words its failure must contain
CORE = [
    ("deny rules ignored", "policy/src/policy.blood", "        if !r.allow && app_matches(r.app, app) {", "        if false && !r.allow && app_matches(r.app, app) {", "shield_blocks_trackers", "expected 403, got 200"),
    ("wrong TLS name accepted", "policy/src/wire.blood", "if a == c { .None } else { .Some(\"sni-mismatch\") }", "if a == c { .None } else { .None }", "wrong_tls_name", "the server answered"),
    ("broken reload clears the rules", "policy/src/policy.blood", "catch { BadRule { .. } => current }", "catch { BadRule { .. } => Policy.empty() }", "broken_reload", "expected 403, got 200"),
    ("box keeps the network", "cli/src/box.blood", '        "--unshare-net",\n', "", "box_reaches_the_internet_only", "OPEN"),
    ("box sees every gate socket", "cli/src/box.blood", '    argv.push("--bind"); argv.push(spec.sock.clone()); argv.push(spec.sock.clone())', '    argv.push("--bind"); argv.push(std.path.parent(spec.sock) ?? "/nonexistent"); argv.push(std.path.parent(spec.sock) ?? "/nonexistent")', "box_sees_only", "codex.sock"),
    ("unsent data dropped at the high-water mark", "gate/src/gate.blood", "if interest == std.sys.Interest.empty() { std.sys.Poll.deregister(mut poll, fd) ?? (); return true }", "", "big_upload", "the upload broke"),
    ("wrong reason in the log", "gate/src/gate.blood", 'let why = "rules-${mode_name(c.mode)}"', 'let why = if fw.is_private_host(c.host) || c.host.starts_with("TRACKER") { "wrong-reason" } else { "rules-${mode_name(c.mode)}" }', "shield_blocks_trackers", "no new log line"),
    ("address check before connecting removed", "gate/src/gate.blood", "if fw.decide_resolved_ip(policy, app, host, addr.ip(), port) == .Allow {", "if true {", "name_pointing_at_a_private_address", "expected 403, got 200"),
    ("local checked before deny", "policy/src/policy.blood", "    if is_denied(p, app, h) { return .Deny }\n    let pins = pinned_ips_for(p, app, h, port)", "    if is_private_host(h) && local_ok(p, app, h, port) { return .Allow }\n    if is_denied(p, app, h) { return .Deny }\n    let pins = pinned_ips_for(p, app, h, port)", "deny_beats_local", "no new log line"),
    ("empty string used when rules cannot be read", "gate/src/gate.blood", '    let text = try { std.sys.Fs.read_text(a[0])? } catch {\n        std.sys.IoError { kind, .. } => { std.sys.Stdio.eprintln("bloodfw-gate: cannot read rules file ${a[0]} (${std.text.show(kind)})"); return 2 }\n        std.Malformed { .. } => { std.sys.Stdio.eprintln("bloodfw-gate: rules file ${a[0]} is not valid UTF-8"); return 2 }\n    }\n    let policy = try { fw.parse_rules(text)? } catch { e => { std.sys.Stdio.eprintln("bloodfw-gate: ${fw.bad_rule_message(e)}"); return 2 } }', '    let text = std.sys.Fs.read_text(a[0]) ?? ""\n    let policy = fw.parse_rules(text) ?? fw.Policy.empty()', "gate_refuses_to_start_without_rules", "still running"),
    ("cached dns answer not rechecked", "gate/src/gate.blood", "    let ips = resolve_cached(mut cache, host)\n    let allowed: Vec<std.sys.SocketAddr> = []\n    let refused_any = false\n    for ip_s in ips {\n        let parsed: Option<std.sys.SocketAddr> = try { .Some(std.sys.SocketAddr.parse_ip(ip_s, port)?) } catch { std.Malformed { .. } => .None }\n        let .Some(addr) = parsed else { continue }\n        if fw.decide_resolved_ip(policy, app, host, addr.ip(), port) == .Allow {", "    let key = fw.normalize_host(host) ?? host.clone()\n    let had_hit = cache.lookup(key).is_some()\n    let ips = resolve_cached(mut cache, host)\n    let allowed: Vec<std.sys.SocketAddr> = []\n    let refused_any = false\n    for ip_s in ips {\n        let parsed: Option<std.sys.SocketAddr> = try { .Some(std.sys.SocketAddr.parse_ip(ip_s, port)?) } catch { std.Malformed { .. } => .None }\n        let .Some(addr) = parsed else { continue }\n        if had_hit || fw.decide_resolved_ip(policy, app, host, addr.ip(), port) == .Allow {", "dns_cache_rechecks_rules", "expected 403, got 200"),
    ("odd spellings fail to connect instead of being refused", "gate/src/gate.blood", '                if fw.decide_port(g.policy, c.app, c.host, c.port) == .Deny {', '                if c.host == "127.1" || c.host == "2130706433" || c.host == "127.0.1" || c.host == "0x7f000001" || c.host == "0177.0.0.1" || c.host == "0" {\n                    deny_reply(c.client, "HTTP/1.1 502 Bad Gateway\\r\\n\\r\\n")\n                    finish(mut g, mut poll, move c, "allow", "dial-failed")\n                    return .None\n                }\n                if fw.decide_port(g.policy, c.app, c.host, c.port) == .Deny {', "loopback_is_closed", "got 502"),
    ("local reaches public ip when localhost resolves public", "policy/src/policy.blood", "    if is_private_host(h) && !is_private_ip(resolved) { return .Deny }", "", "localhost_resolving_to_public", "expected 403, got 200"),
    ("old unusual private allow rejected", "policy/src/policy.blood", "            } else if r.host == h {\n                if parse_ip(r.host) is .Some(rip) {", "            } else if r.host == h {\n                if parse_ip_strict(r.host) is .Some(rip) {", "old_unusual_private_allows", "403"),
    ("bloodfw run falls back to empty policy on bad rules", "cli/src/box.blood", '    let rpath = rules_path()\n    let r_there = std.sys.Fs.exists(rpath) ?? true\n    if !r_there { say("bloodfw: rules file is missing ($rpath); refusing to start $app"); return 1 }\n    let text = try { std.sys.Fs.read_text(rpath)? } catch {\n        std.sys.IoError { .. } => { say("bloodfw: cannot read rules file ($rpath); refusing to start $app"); return 1 }\n        std.Malformed { .. } => { say("bloodfw: rules file is not valid UTF-8 ($rpath); refusing to start $app"); return 1 }\n    }\n    let p = try { fw.parse_rules(text)? } catch {\n        e => { say("bloodfw: ${fw.bad_rule_message(e)} ($rpath); refusing to start $app"); return 1 }\n    }', '    let text = std.sys.Fs.read_text(rules_path()) ?? ""\n    let p = fw.parse_rules(text) ?? fw.Policy.empty()', "run_refuses_bad_rules", "RAN"),
    ("address pin not checked", "policy/src/policy.blood", "        for pin in pins {\n            if pin == resolved { return .Allow }\n        }", "        for _ in pins {\n            return .Allow\n        }", "ssh_pinned_rule_and_device_changed", "expected 403, got 200"),
    ("ssh rule also opens other ports", "policy/src/policy.blood", "    if port == 22 {\n        for r in p.ssh_rules {\n            if !r.is_ip_only && r.app == app && r.host == h {", "    if port > 0 {\n        for r in p.ssh_rules {\n            if !r.is_ip_only && r.app == app && r.host == h {", "ssh_pinned_rule_and_device_changed", "expected 403, got 200"),
    ("ssh rule accepted for another app", "policy/src/policy.blood", "    if port == 22 {\n        for r in p.ssh_rules {\n            if !r.is_ip_only && r.app == app && r.host == h {\n                if r.ip is .Some(ip) { out.push(ip) }\n            }\n        }\n    }", "    if port == 22 {\n        for r in p.ssh_rules {\n            if !r.is_ip_only && r.host == h {\n                if r.ip is .Some(ip) { out.push(ip) }\n            }\n        }\n    }", "ssh_pinned_rule_and_device_changed", "expected 403, got 200"),
    ("non-SSH data accepted", "gate/src/gate.blood", "                c.phase = if fw.is_ssh_opened(g.policy, c.app, c.host, c.port) { Phase.Ssh } else { Phase.Hello }", "                c.phase = if fw.is_ssh_opened(g.policy, c.app, c.host, c.port) { Phase.Relay } else { Phase.Hello }", "ssh_protocol_enforcement_and_byte_relay", "non-SSH client data was answered"),
    ("deny checked after ssh", "policy/src/policy.blood", "    if is_denied(p, app, h) { return .Deny }\n    let pins = pinned_ips_for(p, app, h, port)\n    if pins.len() > 0 {\n        for pin in pins {\n            if !is_ssh_forbidden_ip(pin) && !is_denied(p, app, ip_text(pin)) { return .Allow }\n        }\n        return .Deny\n    }", "    let pins = pinned_ips_for(p, app, h, port)\n    if pins.len() > 0 {\n        for pin in pins {\n            if !is_ssh_forbidden_ip(pin) { return .Allow }\n        }\n        return .Deny\n    }\n    if is_denied(p, app, h) { return .Deny }", "ssh_deny_offline_modes_and_removal_with_dns_cache", "no new log line"),
    ("removing a device keeps the line saved with its old address", "policy/src/policy.blood", "        if (!d.name.is_empty() && norm.contains(d.name)) || ips.contains(d.ip) {", "        if ips.contains(d.ip) {", "remove_moved_device", "100.64.0.9"),
    ("approving a device rewrites every device line of the app", "policy/src/policy.blood", "        if d.app != app || d.name != want || (want.is_empty() && d.ip != ip) { continue }", "        if d.app != app { continue }", "device_edits_preserve", "approving one device rewrote another"),
    ("pinned name answered from the cache", "gate/src/gate.blood", "    if fw.has_pinned_rule(policy, app, host, port) { forget(mut cache, host) }", "", "pinned_dns_lookup", "stale DNS cache"),
    ("reserved IPv6 reachable", "policy/src/policy.blood", "    if b[0] < 32 || b[0] > 63 { return true }", "    if b[0] == 254 || b[0] == 255 { return true }\n    if b[0] < 32 || b[0] > 63 { return false }", "reserved_ipv6", "expected 403, got 200"),
    ("box ssh drops the host key settings", "cli/src/main.blood", '        if k == "proxycommand" || k == "proxyjump" || k == "proxyusefdpass" { continue }', '        if k == "proxycommand" || k == "proxyjump" || k == "proxyusefdpass" || k == "userknownhostsfile" || k == "stricthostkeychecking" { continue }', "preserves_system_trust", "did not refuse the revoked key"),
    ("SSH into this computer not checked", "gate/src/gate.blood", "            if guards_self(policy, app, port) && !(", "            if false && guards_self(policy, app, port) && !(", "ssh_to_this_computer_is_refused", "expected 403, got 200"),
    ("half close cuts the other direction", "gate/src/gate.blood", "                if may_half || c.phase == .Relay {", "                if false {", "half_close", "lost bytes"),
    # Part B: private box planted bugs
    ('setup follows a link out of the private home', 'cli/src/private.blood', 'std.os.o_directory() | std.os.o_nofollow() | std.os.O_CLOEXEC\n        let next', 'std.os.o_directory() | std.os.O_CLOEXEC\n        let next', 'never_writes_through_a_link', 'AssertionError'),
    ('setup misses keys in a table of secrets', 'cli/src/private.blood', 'if (secret_table || is_secret_key_name(key))', 'if is_secret_key_name(key.replace("API_TOKEN", ""))', 'finds_secrets_inside', 'secret table copied'),
    ('copied files are not looked into', 'cli/src/private.blood', 'if why.len() > 0 { return "secret-looking', 'if why.len() > 99 { return "secret-looking', 'finds_secrets_inside', 'AssertionError'),
    ('linked firewall settings can be approved', 'cli/src/projects.blood', '    for d in host.real {\n        if is_same', '    for d in host.real {\n        if false && is_same', 'projects_follow_links', 'AssertionError'),
    ('removing follows the link that stands there now', 'cli/src/projects.blood', 'let target = if saved { written }', 'let target = if saved && false { written }', 'projects_follow_links', 'AssertionError'),
    ('inner approval hides parent', 'cli/src/box.blood', 'while parent != top {', 'while !approved.contains(parent) && parent != top {', 'nested_approval_order', 'nested approval'),
    ('venv launcher discarded', 'cli/src/box.blood', 'if relative_input { exec_cmd[0] = hp.clone() }', 'if relative_input { exec_cmd[0] = resolved.clone() }', 'venv_launch', 'venv prefix'),
    ('multiple hard links allowed', 'cli/src/box.blood', 'st.kind == .File && st.nlink == 1', 'st.kind == .File', 'program_errors', 'hard-linked program started'),
    ('relative program loses protection', 'cli/src/box.blood', '} else if in_proj {', '} else if in_proj && !relative {', 'agent_program_is_read_only', './agent'),
    ('quoted table is ignored', 'cli/src/private.blood', 'if !part.contains("/") && is_secret_key_name(part.trim())', 'if !head_v.contains("\\"") && !part.contains("/") && is_secret_key_name(part.trim())', 'finds_secrets_inside', 'quoted table copied'),
    ('private settings overwritten', 'cli/src/private.blood', 'std.os.O_EXCL | std.os.o_nofollow()', 'std.os.O_TRUNC | std.os.o_nofollow()', 'finds_secrets_inside', 'private config overwritten'),
    ('agent program in a project is writable', 'cli/src/box.blood', 'argv.push("--ro-bind-fd"); argv.push("${am.fd}")', 'argv.push("--bind-fd"); argv.push("${am.fd}")', 'agent_program_is_read_only', 'AssertionError'),
    ("other makers' keys reach the agent", 'cli/src/box.blood', '    for o in own { if name.starts_with(o) { return true } }\n    false', '    for o in own { if name.starts_with(o) { return true } }\n    name.ends_with("_API_KEY")', 'agent_program_is_read_only', 'variables in the box'),
    ('broken extensions pass', 'policy/src/wire.blood', 'if !extension_ok(m, ty, body, len) ||', 'if false ||', 'broken_hello_insides', 'broken hello'),
    ('server is read while a private hello is held', 'gate/src/gate.blood', '(!c.checked && c.inbox.len() == 0) }', '!c.checked }', 'private_service_cannot_push', 'AssertionError'),
    ('silent gate is called stopped', 'policy/src/state.blood', '    t > 0 && now <= t.to_u64() + STATE_STALE', '    t > 0 && now < t.to_u64()', 'status_is_honest', 'AssertionError'),
    ('conversations of a sibling folder are taken', 'cli/src/box_setup.blood', 'if is_same_or_inside(cwd, a) { break true } } else { false }); if !ok', 'if cwd.starts_with(a) { break true } } else { false }); if !ok', 'box_setup_links_secrets', 'AssertionError'),
    ("Ctrl+C ends the box around the agent", "jail/bloodfw-box-exec.c", "terminal_keys(SIG_IGN);", "terminal_keys(SIG_DFL);", "terminal_pty", "GOT_SIGINT"),
    ("the agent cannot be stopped with Ctrl+C", "jail/bloodfw-box-exec.c", "    terminal_keys(SIG_DFL);\n", "", "terminal_pty", "did not end on its key"),
    ("real home visible inside box", "cli/src/box.blood", '    argv.push("--bind"); argv.push(spec.private_home.clone()); argv.push(spec.real_home.clone())', '    argv.push("--bind"); argv.push(spec.real_home.clone()); argv.push(spec.real_home.clone())', "box_cannot_change_its_rules", "edited its own rules"),
    ("outside socket usable in approved project", "jail/bloodfw-box-exec.c", "    if (!scope_only) {\n        attr.handled_access_fs = LANDLOCK_ACCESS_FS_RESOLVE_UNIX;\n    }", "    if (0 && !scope_only) {\n        attr.handled_access_fs = LANDLOCK_ACCESS_FS_RESOLVE_UNIX;\n    }", "box_cannot_use_outside_sockets", "OPEN"),
    ("Landlock failure ignored", "jail/bloodfw-box-exec.c", "    if (apply_landlock(scope_only) != 0) {", "    if (apply_landlock(scope_only) != 0 && 0) {", "box_landlock_blocks_outside_sockets", "SHOULD_NOT_RUN"),
    ("faked box marker trusted by wrapper", "jail/wrap/claude", 'if [ "$in_box" = 1 ]; then exec "$real" "$@"; fi', 'if [ "$in_box" = 1 ] || [ -n "$BLOODFW_APP" ]; then exec "$real" "$@"; fi', "wrapper_ignores_a_faked_box_marker", "start unboxed"),
    ("unapproved folder accepted without prompt", "cli/src/box.blood", "    if !cwd_ok {", "    if false && !cwd_ok {", "box_projects_approvals_symlinks", "allow-project"),
    ('symlink followed after project approval', 'cli/src/projects.blood', '    let flags = std.os.O_RDONLY | std.os.o_nofollow() | (if dir { std.os.o_directory() } else { 0i32 })\n    let raw = try { std.os.Libc.open(expected, flags, 0u32)? } catch {\n        std.os.Errno { code } => {\n            if code == std.os.ELOOP { return .Err("folder $expected is now a symlink; refusing it") }\n            if code == std.os.ENOENT { return .Err("folder is missing: $expected") }\n            if code == std.os.ENOTDIR { return .Err("path is no longer a directory: $expected") }\n            return .Err("cannot open folder $expected (errno $code)")\n        }\n    }\n    let actual = try { std.sys.Fs.read_link("/proc/self/fd/$raw")? } catch {\n        std.sys.IoError { .. } => {\n            std.os.close_quiet(std.os.from_raw(raw))\n            return .Err("cannot verify opened folder $expected")\n        }\n    }\n    if actual != expected {\n        std.os.close_quiet(std.os.from_raw(raw))\n        return .Err("folder $expected now resolves to $actual; refusing it")\n    }\n', '    let flags = std.os.O_RDONLY | (if dir { std.os.o_directory() } else { 0i32 })\n    let raw = try { std.os.Libc.open(expected, flags, 0u32)? } catch {\n        std.os.Errno { code } => {\n            if code == std.os.ELOOP { return .Err("folder $expected is now a symlink; refusing it") }\n            if code == std.os.ENOENT { return .Err("folder is missing: $expected") }\n            if code == std.os.ENOTDIR { return .Err("path is no longer a directory: $expected") }\n            return .Err("cannot open folder $expected (errno $code)")\n        }\n    }\n', 'box_projects_approvals_symlinks', 'LEAKED'),
]
# ================= Part A: the gate and honest status (start of block) =================
CORE += [
    # A wrong "fix" for a missing name must not turn its test green.
    ("nameless TLS hangs instead of being refused", "gate/src/gate.blood", '        let why = if h is .Need {', '        if h is .NoSni { return .Some(c) }\n        let why = if h is .Need {', "tls_without_a_name", "hung"),
    ("the hello is accepted at its name, the rest unread", "policy/src/wire.blood", "            if normalize_host(name).is_none() { return .Bad }", "            if normalize_host(name).is_none() { return .Bad }\n            return .Sni { name }", "one_matching_tls_name", "the server answered"),
    ("a bare public address needs no rule", "policy/src/policy.blood", "    if parse_ip(h).is_some() { return if address_rule(p, app, h, port) { .Allow } else { .Deny } }\n", "", "bare_public_address", "200"),
    ("stalled requests are never closed", "gate/src/gate.blood", "        if c.phase != .Relay && late(c) {", "        if false && c.phase != .Relay && late(c) {", "silent_connections", "still open"),
    ("no limit on open connections", "gate/src/gate.blood", "mine >= MAX_PER_APP || all >= MAX_TOTAL", "mine >= 100000 || all >= 100000", "connections_are_limited", "129th"),
    ("a direction may hold twice as much", "gate/src/gate.blood", "pub const HIGH_WATER: u64 = 229376", "pub const HIGH_WATER: u64 = 524288", "holds_at_most", "KB for"),
    ("Host header not required", "policy/src/wire.blood", "    if hosts > 1 || (hosts == 0 && minor == 49) { return .Bad }\n", "", "checked_strictly", "200"),
    ("Offline leaves connections open", "gate/src/gate.blood", "        if changed { close_offline(mut g, mut poll) }\n", "", "offline_closes", "still open"),
    ("a view holds every app's rules", "gate/src/gate.blood", "        one.rules_lines = fw.app_lines(g.applied_text, app)", "        for line in g.applied_text.lines() { one.rules_lines.push(line.clone()) }", "publishes_its_state", "codex"),
    ("a dead gate still counts as running", "cli/src/main.blood", "let running = time > 0 && now <= time + fw.STATE_STALE", "let running = time > 0", "status_tells", "gate"),
]
# ================= Part A (end of block) =================
# Wrong "fixes" for known gaps: these must not turn the gap's test green.
GAPS = []
PLANTS = [(*p, True) for p in CORE] + [(*p, False) for p in GAPS]


def run(cmd, cwd, env): return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=110)


def build(src, d, env):
    for sub in ("tmp", "out"): (d / sub).mkdir()
    for entry, out in (("gate.main", "bloodfw-gate"), ("bloodfw.main", "bloodfw"), ("fwmcp.main", "bloodfw-mcp")):
        b = run(["blood", "build", entry, "-o", str(d / "out" / out)], src, env)
        if b.returncode or not (d / "out" / out).exists(): return (b.stdout + b.stderr)[-600:] or "no program came out"
    cc = env.get("BLOOD_CC") or shutil.which("clang") or "clang"
    bc = run([cc, "-O2", "-Wall", "-Wextra", "-Werror", "-o", str(d / "out" / "bloodfw-box-exec"), "jail/bloodfw-box-exec.c"], src, env)
    if bc.returncode or not (d / "out" / "bloodfw-box-exec").exists(): return (bc.stdout + bc.stderr)[-600:] or "bloodfw-box-exec did not come out"
    return ""


def attempt(p, base):
    """p=None builds the untouched code and checks that every core test used here passes first."""
    name, file, old, new, word, words, control = p or ("control", "", "", "", "", "", True)
    d = pathlib.Path(tempfile.mkdtemp(prefix="p.", dir=base)); src = d / "src"
    env = {**os.environ, "TMPDIR": str(d / "tmp"), "BLOOD_DB": str(d / "store"), "BLOOD_JOBS": "4"}
    try:
        shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", "bin", "build", "logs", ".blood"))
        if p:
            f = src / file; text = f.read_text()
            if text.count(old) != 1: return 2, f"CANNOT TRY  {name}: the code it changes was not found once in {file}"
            f.write_text(text.replace(old, new))
        why = build(src, d, env)
        if why: return 2, f"CANNOT TRY  {name}: build failed\n{why}"
        go = lambda w: run([PY, "-B", "tests/suite.py", "--bin", str(d / "out"), "all", "-k", w], src, env)
        if not p:
            for q in CORE:
                r = go(q[4])
                if r.returncode: return 2, f"CANNOT TRY  anything: {q[4]} does not pass on the real code:\n{r.stdout[-500:]}"
            return 0, "CONTROL  every test used here passes on the real code"
        r = go(word)
        if r.returncode == 1 and words in r.stdout and "CANNOT RUN" not in r.stdout: return 0, f"CAUGHT  {name}"
        if r.returncode == 0: return 1, f"MISSED  {name}"
        return 2, f"CANNOT TRY  {name}: failed, but not because of the planted bug:\n{r.stdout[-500:]}"
    except subprocess.TimeoutExpired: return 2, f"CANNOT TRY  {name}: timed out"


def main(a):
    jobs = int(a[1]) if len(a) == 2 and a[0] == "--jobs" and a[1].isdigit() and int(a[1]) else 3
    codes = []
    with tempfile.TemporaryDirectory(prefix="bsb-plant.") as base, concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        for code, text in pool.map(lambda p: attempt(p, base), [None, *PLANTS]): codes.append(code); print(text, flush=True)
    print(f"\n{codes[1:].count(0)} of {len(PLANTS)} planted bugs caught" + ("" if codes[0] == 0 else ", but the control failed, so this counts for nothing"))
    return max(codes)


if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
