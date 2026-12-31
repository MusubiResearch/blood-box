# Blood Firewall Design

A local firewall, written in Blood, that stops AI apps from sending telemetry. Triggered by Anthropic's Umber Finch device-check test in Claude Desktop (ran 2026-12-15 to 12-27, now removed; https://support.claude.com/en/articles/19289096-removing-a-fraud-prevention-test-from-claude).

## The Big Idea
- Don't trust apps to obey a proxy setting. Put each AI app in a box with no internet at all.
- The only door out of the box is the Blood gate. The gate checks every connection against a rule list.
- Model API: allowed. Telemetry hosts: blocked. Everything: logged.
- If the gate crashes, the door stays shut (fail closed).

## Layers (Strongest First)
1. **Jail:** each AI tool runs in its own network namespace with no uplink (bwrap `--unshare-net`, tested with bubblewrap 0.13.1). Apps that ignore proxies just fail.
2. **Door:** a tiny Blood forwarder inside the jail listens on 127.0.0.1 and passes bytes over a unix socket to the gate outside. (inferred design; needs a prototype)
3. **Gate:** Blood daemon. Reads the HTTP CONNECT target or the TLS ClientHello SNI, asks the policy, then splices or refuses.
4. **DNS stub:** inside the jail, a Blood DNS server answers only allowed names. Blocks DNS tunnelling and keeps hardcoded-IP tricks useless (no route anyway).
5. **Backstop for desktop GUI apps** that can't be jailed easily: launch them in their own systemd slice, then an nftables `inet` table with `socket cgroupv2` rules: allow loopback proxy only, drop UDP 443 (QUIC), default drop. Fed by systemd `NFTSet=` so cgroup IDs stay fresh.
6. **Off-switches:** set every official telemetry switch anyway (cheap, reduces noise).

## Where Blood Is Strong Here
- **Pure policy core:** the decision function has no `needs` at all, so the compiler proves it can't touch files or the network. Package `caps: []`. Only the gate layer gets `std.sys.Net`.
- **Model-checked rules (pkg/verify):** properties to prove over every state: a blocked host is never allowed; deny beats allow; rule reload is all-or-nothing; a crashed or restarting gate never lets a connection through; per-app rules never leak to another app.
- **Fuzzed parsers:** we write our own SNI and DNS parsers (no ClientHello parser is exported in 0.0.26 pkg.sig). Checked bounds and overflow trap instead of corrupting memory; `blood test --fuzz` and `verify.property` with shrinking.
- **Simulated network tests:** `std.sim.SimNet` and `std.sys.DnsTable` let tests inject resets, timeouts and odd DNS answers with no real network.
- **Speed:** `std.sys.Poll` (epoll) or `std.sys.Uring`, zero-copy-ish splicing; pin `@budget(max_heap_allocs: 0)` on the hot relay path.
- **Live view:** pkg/tui dashboard: app, host, allowed or blocked, bytes.
- **The gate itself sends nothing anywhere.** Blood has no telemetry ("Blood sends no usage data", README).

## Honest Limits
- Blood is pre-alpha with known ownership-checker gaps (SECURITY.md). The jail and nftables do the hard enforcement; Blood is the brain and the logbook.
- Hostname rules can't split one host by path. Claude Code sends telemetry to `api.anthropic.com/api/event_logging/v2/batch` on the same host as `/v1/messages`. Fix: official switches. Path filtering would need TLS interception; Blood's TLS is unaudited, so if ever done, use an audited library, and note pinned apps will refuse it and a local CA is itself detectable.
- ECH (encrypted SNI) hides hostnames for some Cloudflare-fronted hosts. Jail plus DNS stub still limits where traffic can go.
- No kernel code: Blood has no freestanding target. NFQUEUE prompts would need FFI to libnetfilter_queue.
- Other firewalls (such as ufw) may be active. Use a separate `inet` table and test that both coexist.

## Build Plan
1. **Policy core + proofs** (S): rule types, decision function, pkg/verify model with the five properties, mutation tests.
2. **Gate** (M): CONNECT + SNI proxy, fuzzed SNI parser, JSON log, tui view. Test on SimNet.
3. **Jail launcher** (M): `bloodfw run claude`: bwrap no-net jail, in-jail forwarder, DNS stub.
4. **Backstop** (S): slices + nftables cgroup table for GUI apps; UDP 443 drop.
5. **Maybe later:** NFQUEUE "allow this?" prompts; path-level filtering.


## Pass Bar
- Speed: apps keep at least 90% of normal speed through the gate (chat round trips and large downloads, measured with and without the gate, interleaved runs).
- Blocking: at least 90% of telemetry attempts stopped, counted per app from known telemetry hosts and paths in the gate log and a test run with official switches off. Same-host path telemetry (api.anthropic.com event_logging) counts as stopped only via the official switches.
