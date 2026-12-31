# Changelog

## Unreleased
- Arch package 0.8.0-5 adds desktop confirmation for publishing a GitHub release from an approved repository and an existing tag. Requires Zenity and GitHub CLI on the desktop.

## 0.8.0-4 (2026-12-31)
- GitHub (Ctrl+6) lists repositories from the desktop GitHub CLI account. Search by owner or repository and confirm access per agent. Manual entry remains available under **By agent**.
- Tailscale (Ctrl+5) shows device availability and per-agent SSH permissions. Blocked SSH messages point to the desktop controls.
- The read-only `check_host` tool reports conditional SSH access for unpinned hostnames that still need an address check.
- Arch package revision 0.8.0-4 includes these changes.
- The app is now called Blood Box everywhere (was Blood Security Box). The package is `blood-box`; the old
  install path stays as a link. Commands are unchanged (`bloodfw`).
- Built with Blood 0.0.28.

## 0.8.0 (2026-12-30)
- Private box:
  - Boxed agents no longer see your real home, firewall rules/settings/logs, service files, shell startup files, session bus, Tailscale socket, or other agents' homes. Each app gets a lasting private home at `~/.local/share/bloodfw/homes/APP` mounted at your normal home path, read-only `/usr`, a small made-up `/etc`, fresh `/tmp`, `/run` and `/var`, and only its own gate socket and read-only view folder.
  - Landlock helper (`bloodfw-box-exec`) waits for the gate door to be ready (no fixed 200 ms sleep) and blocks outside Unix sockets and signals. Fails closed if any limit cannot be set up. Codex uses a relaxed profile (nested userns and scope-only Landlock) so `codex sandbox` keeps working.
  - Project approvals: `bloodfw allow-project`, `remove-project`, and `projects` (saved atomically with locking in `~/.config/bloodfw/projects`). Refuses home, firewall files, other agents' homes, and folders that later become symlinks to elsewhere. Prompts once in a terminal (`once`/`always`/`no`); refuses with the exact command without a terminal (such as T3 Code). Warns clearly for Git worktrees whose `.git` lives outside approved folders.
  - Nested project approvals protect parent folders in either order. Virtual environments keep their Python packages. Missing commands exit cleanly. Setup filters YAML and INI secret groups.
  - Codex starts with a fresh firewall-only config. Setup preserves existing private settings and skips host settings. Relative project launches now protect the executable and its parent paths.
  - First-time setup: `bloodfw box-setup APP` creates the private home, lists and optionally copies safe settings, instructions, skills and Git name/email (never logins or keys), and offers to share detected tool folders read-only.
  - What the relaxed Codex box leaves open: an agent in it can use Unix sockets that programs outside the box have open inside its approved project folders. No other app's box can. Do not approve a folder for Codex that holds such a socket.
  - Setup looks inside every file it copies and leaves out any that hold a token, a key or a login, also in nested settings. It never writes through a link in the private home. Old conversations are picked by the folder they say they were started in.
  - Each agent gets only its own maker's variables: Claude's box no longer sees `OPENAI_API_KEY`, for example.
  - The agent's own program is read-only, also inside an approved project. `box-setup` adds the read-only firewall tools to Claude's and Codex's private homes.
  - A folder that your home links to for firewall files, SSH keys, service files or shell startup files (a dotfiles folder, for example) cannot be approved.
  - Wrappers and `bloodfw` no longer trust `BLOODFW_APP` or any environment variable as proof of being in the box; `mode`, device commands and project commands refuse inside the box; `BLOODFW_BYPASS=1` works only outside the box.
  - Terminal sessions omit `--new-session` (after checking `dev.tty.legacy_tiocsti == 0`) so resize and Ctrl+C work, and Ctrl+C reaches the agent without ending its box; non-terminal sessions use `--new-session`. T3 Code's attachment folder is mounted read-only when launched by T3 Code.
- Shield and Strict: traffic to the internet must start with a complete, valid TLS hello with exactly one name, equal to the host asked for. Plain text, a missing name and broken TLS are refused.
- SSH (port 22) to a public host still works in Shield without a rule, when both sides start with an SSH line.
- The inside of the standard TLS extensions is checked too. A CONNECT target that is not a valid host gets 400.
- A bare public IP address now needs `allow APP IP PORT`. **Check your rules:** a line like `allow APP PUBLIC_IP` without a port now opens nothing; `bloodfw status` warns about it.
- Requests are checked strictly; HTTP/1.1 needs a matching `Host` header. Unfinished requests are closed after 15 seconds.
- Limits: 128 open connections per app, 384 in all, 512 KB held per connection.
- Offline now closes an app's open connections.
- `bloodfw status`, the window and the MCP read the gate's published state: stopped, stale and "still on older rules" are shown the same way, and `status` exits with an error then.
- When a gate runs that publishes nothing (an older version during an update), `status`, the window and the MCP say they cannot tell what is filtered, instead of calling it stopped. With broken rules they show the default mode in force.
- Not changed: private-address, `local`, device and `ssh` rules, and Off.
- After updating, restart the gate (`bloodfw-setup --restart`). An old gate publishes no state, so the new tools cannot tell what it filters and say so.

## 0.7.1 (2026-12-30)
- Fixed: an agent could be allowed to SSH into the computer it runs on, which gives a shell outside the box. In Shield and Strict the gate now refuses port 22 on every address of this computer, whichever rule would allow it.
- `bloodfw allow-device` and the window refuse this computer. `bloodfw devices` marks it. An old rule for it can still be removed.
- `bloodfw status` and the Rules page warn about a `local APP 22` line.
- Install: the package builds the programs itself from source and takes nothing from `bin/` or `/usr/local`. The window is now optional (`BLOODFW_WINDOW=1`).
- `bloodfw-setup`: nothing that runs is copied into your home. It turns on the packaged service, changes nothing on a second run, handles bash, zsh and fish, moves a hand-made install aside, and `--undo` takes out everything it changed. After an update, `--restart` moves the gate to the new program.
- The kernel backstop is no longer installed. It is not safe yet. If you turned it on before: `sudo systemctl disable --now bloodfw-backstop@$USER.timer && sudo nft delete table inet bloodfw`.

## 0.7.0 (2026-12-30)
- SSH and Tailscale inside the box, for the devices you choose: a Devices page in the window, and `bloodfw devices`, `allow-device` and `remove-device`. Each device is pinned to its address.
- New window: Home, Activity, Rules, Devices and About, plain reasons for every block, keyboard use, small sizes, a light theme. New logo.
- Private addresses are closed however they are written, including names that point to them, the Tailscale range and IPv6.
- The gate refuses to start without valid rules, keeps the last good ones on a bad reload, and needs `no-blocklist` in a file that has no deny line.
- `bloodfw mode` refuses unknown apps and never invents a rules file. Changes made at the same moment are not lost.
- Half-closed connections no longer lose their last data.
- End-to-end tests in a sealed box, planted bugs, and tests of the test tools.
- `allow APP localhost` no longer opens this computer. Use `local APP PORT`.

## 0.6.0 (2026-12-29)
First full version of Blood Firewall.
- Rules engine with per-app modes (shield, strict, offline, off), model-checked; private addresses closed by default.
- Gate: CONNECT proxy with SNI check, JSON log with timestamps, heartbeat, DNS cache, backpressure fix for large uploads.
- Box: bubblewrap jail with only the gate as a way out; `local` rules for one loopback port.
- Auto-boxing wrappers for terminal and T3 Code.
- Kernel backstop (nftables) with hourly refresh.
- Window (`bloodfw-gui`), read-only MCP (`bloodfw-mcp`), launcher entry and icon, Arch package, `bloodfw-setup`.
- Conformance test linking the real reload path to the proven model; rules are now always saved atomically.
