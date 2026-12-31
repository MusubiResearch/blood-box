# Roadmap

Goal: AI apps keep their internet, trackers stay home, and the firewall always tells the truth about its state. It is a privacy tool. It does not promise to contain hostile code.

## Done
- Rules engine and gate, model-checked, with every address checked right before connecting.
- A box per app with no way out except the gate.
- SSH and Tailscale, only for the devices you choose.
- The window, the command line, and a read-only MCP server.
- Tests that can fail: a sealed end-to-end suite, planted bugs, and tests of the test tools.

## Next
1. **A private box.** Each agent gets its own home folder and only the projects you approve, so it cannot reach the firewall's rules or other programs' sockets.
2. **Stricter connections.** Refuse broken or nameless TLS, close connections that never finish starting, and limit how many one app can hold.
3. **A safe kernel backstop.** The root part accepts checked addresses only, and keeps the last good list when anything fails.
4. **Honest status everywhere.** The gate publishes its real state, and every tool reads that.
5. **Clean install, update and undo.** The package builds from a clean copy, and undo puts everything back.
6. **One slow site never holds up the others.**

`scripts/check-all.sh` says NOT READY until the known gaps in the README are closed.

## Pass Bar For A Release
- At least 90% of normal speed with the firewall on.
- At least 90% of tracker attempts stopped, measured per app. Apps not measured are listed as not measured.
- If the firewall stops, boxed apps lose their network. They never fall back to open.
- All tests green, no lint findings, and every claim in the README backed by a test or a result.

## Later
"Allow this?" pop-ups for new hosts, rule packs per app, and path-level filtering.
