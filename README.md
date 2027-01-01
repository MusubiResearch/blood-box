<div align="center">

<img src="app/blood-firewall.svg" alt="" width="84">

# BloodBox

**Archived December 31, 2026.** Development is paused. No updates or security fixes are planned while this repository is archived. The documentation below is kept for reference.

**Control what your AI coding agents can access on Linux.**

Run each agent in its own workspace. Choose which sites it can reach, which GitHub repositories it can use and which Tailscale devices it can connect to.

[![Version](https://img.shields.io/badge/version-0.8.0-b91c1c?style=flat-square)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-222222?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Linux%20(Omarchy%20%2F%20Arch)-1793d1?style=flat-square)](#install)
[![Language](https://img.shields.io/badge/written%20in-Blood%200.0.28-881337?style=flat-square)](https://blood-lang.org)

[Overview](#overview) • [Architecture](#architecture) • [Quickstart](#install) • [CLI & Rules](#usage) • [GitHub](#github-logins-key-door) • [Tailscale](#ssh--tailscale-devices) • [Benchmarks](#benchmarks) • [Security Model](#security-model--limits)

</div>

---

<p align="center">
  <img src="docs/screenshot.png" alt="BloodBox Home with network activity and filtering modes for each agent" width="860">
</p>

> **Early software.** Written in [Blood](https://blood-lang.org) 0.0.28 (pre-alpha). BloodBox is a local-first privacy and containment layer that keeps agents from phoning home or wandering across your filesystem and network. It is not a hardened VM boundary against hostile kernel exploits.

---

## Overview

**BloodBox** by **Musubi Research** gives every AI coding agent (Claude Code, Codex, Gemini CLI, Cursor, Grok, and custom CLIs) its own isolated Linux environment—no Docker daemon or container images required.

| Component | Role |
|---|---|
| **Agent sandbox** | Bubblewrap + Landlock isolation with a persistent private home per agent, explicit project folder approvals, and stripped environment variables. |
| **Firewall** | ~4 MB CONNECT proxy gate that inspects every resolved IP and TLS ClientHello SNI, blocks telemetry and private LAN/Tailscale addresses, and fails closed. |
| **Device Access** | Per-app SSH & Tailscale allowlisting with pinned IPs, filtered `known_hosts`, and zero private-key exposure inside the box. |
| **Key Door** | Brokered GitHub HTTPS login outside the box—agents can fetch/push only to scoped repositories without ever seeing your `gh` token. |
| **Native Window & MCP** | Optional native `bloodfw-gui` desktop app (Wayland/wgpu) and read-only `bloodfw-mcp` server so agents can inspect status without changing rules. |

### Firewall Modes

| Mode | What the agent can reach |
|---|---|
| **Shield** *(default)* | The public internet, minus known trackers and all private/LAN/Tailscale addresses |
| **Strict** | Only hosts you explicitly allow (`deny` still wins; private addresses stay closed) |
| **Offline** | Nothing (switching to Offline terminates open connections within 2 seconds) |
| **Off** | Everything, including private and denied addresses (firewall off for that app) |

---

## Architecture

```text
┌──────────────────────────────────────────────────────────────────────┐
│  Agent Box (Bubblewrap + Landlock + Private Home + Approved Projects)│
│  No DNS · No UDP · No direct internet · No host ~/.ssh or ~/.config  │
└───────────────────┬───────────────────────────────┬──────────────────┘
                    │ per-app Unix socket           │ loopback :18081
                    ▼                               ▼
┌────────────────────────────────────┐   ┌─────────────────────────────┐
│  BloodBox gate (~4 MB)             │   │  Key Door (bloodfw-login)   │
│  • Verifies resolved IP & TLS SNI  │   │  • Uses host `gh` outside   │
│  • Blocks telemetry & private IPs  │   │  • Enforces repo scopes     │
│  • Model-checked reload & policy   │   │  • Never leaks credentials  │
│  • Fails closed if gate stops      │   └──────────────┬──────────────┘
└───────────────────┬────────────────┘                  │
                    │                                   │
                    ▼                                   ▼
     Public APIs / Approved SSH Devices       Scoped GitHub HTTPS
```

### Key Guarantees
- **Fails closed:** If the gate stops or a required sandbox limit cannot be applied, boxed apps are offline or refuse to start—never open.
- **Honest status:** The gate publishes live state once per second (`$XDG_RUNTIME_DIR/bloodfw/state.json`). `bloodfw status`, `bloodfw-gui`, and `bloodfw-mcp` all read from the same source of truth.
- **Formally checked policy:** The rules engine and crash/reload behavior are model-checked with Blood's `verify`, backed by conformance tests, end-to-end sealed-box tests, and 62 planted-bug checks.

---

## Benchmarks

Measured on one Arch/Omarchy machine (2026-12-29):

| Metric | Result | Details |
|---|---|---|
| **Large download (25 MB)** | **96% of direct** | 14 interleaved runs ([BENCH-2026-12-29.md](docs/BENCH-2026-12-29.md)) |
| **Small API requests (30x)** | **~100% of direct** | 6 interleaved runs ([BENCH-2026-12-29.md](docs/BENCH-2026-12-29.md)) |
| **Telemetry blocking (Codex)** | **8 / 8 blocked** | Blocked Statsig (`ab.chatgpt.com`) while Codex kept working ([BLOCKING-2026-12-29.md](docs/BLOCKING-2026-12-29.md)) |
| **Gate memory footprint** | **~4 MB** | Native Blood binary |

*Not yet benchmarked: Cursor, VS Code, Gemini CLI.*

---

## Install

### Requirements
- **Omarchy** or another Arch-based Linux distribution on `x86_64` with `systemd`.
- Build tools:
  ```bash
  sudo pacman -S --needed base-devel clang git bubblewrap python
  ```
- **Blood 0.0.28** on `PATH` ([blood-lang.org](https://blood-lang.org)) and **Clang 23** (set `BLOOD_CC=/path/to/clang` if needed).
- *(Optional, for `bloodfw-gui` only)*: [wgpu-native v29](https://github.com/gfx-rs/wgpu-native/releases) headers in `/usr/local/include/webgpu` and `libwgpu_native.so` in `/usr/local/lib`, on Wayland.

### Build & Setup
```bash
git clone https://github.com/MusubiResearch/blood-box.git
cd blood-box/packaging/arch

makepkg -si                       # gate, CLI, login door, and MCP
# BLOODFW_WINDOW=1 makepkg -si    # use this instead to also build bloodfw-gui

bloodfw-setup                     # run as your own user, not root
bloodfw-setup --t3 --mcp          # optional: wire T3 Code (close it first) and read-only MCP
```

Binaries install under `/usr/lib/blood-box` (owned by root). Your rules and state live in your real home (`~/.config/bloodfw/rules`, `~/.local/state/bloodfw`), which boxed agents cannot see or modify.

### Desktop controls

Open **BloodBox** from the application launcher or run `bloodfw-gui` if you installed the desktop window. **Home** shows each agent’s filtering mode. **Activity** shows connections and **Rules** shows the policy. Use [GitHub](#github-logins-key-door) for repository access and [Tailscale](#ssh--tailscale-devices) for device access.

### First Use
Open a new terminal, initialize private homes, approve a project folder, and launch:

```bash
bloodfw box-setup claude               # creates private home; asks before copying safe settings/tools
bloodfw box-setup codex
bloodfw allow-project claude ~/myproj  # approve a project folder
command -v claude                      # /usr/lib/blood-box/wrap/claude
claude                                 # starts boxed; log in once inside
bloodfw status                         # inspect modes, allowed, and blocked counts
```

---

## Usage

### Common Commands
```bash
bloodfw status                          # modes and allowed/blocked counts
bloodfw mode codex strict               # shield | strict | offline | off
bloodfw box-setup claude                # create private home & copy safe settings/tools
bloodfw projects                        # list approved project folders
bloodfw allow-project claude ~/myproj   # approve a project folder
bloodfw remove-project claude ~/myproj  # revoke a project folder
bloodfw devices                         # list Tailscale devices and allowed agents
bloodfw allow-device claude devbox      # allow SSH to devbox (pinned IP)
bloodfw remove-device claude devbox     # revoke SSH access to devbox
bloodfw allow-login codex github.com repo:OWNER/PROJECT   # scoped GitHub HTTPS access
bloodfw remove-login codex github.com repo:OWNER/PROJECT  # revoke GitHub HTTPS access
bloodfw run claude                      # run any command inside the box
bloodfw-gui                             # launch native window (if built)
```

### Rules (`~/.config/bloodfw/rules`)
Rules live in `~/.config/bloodfw/rules`:

    mode * shield
    allow claude api.anthropic.com
    # open one port on a bare IP address, private or public
    allow claude 192.168.1.50 8080
    # one approved device, as `bloodfw allow-device` writes it (SSH only, pinned to its address)
    device claude devbox.tail-example.ts.net 100.64.0.9
    # by hand: SSH (port 22) to a named device pinned to its address, a bare Tailscale/LAN IP, or a public host
    ssh claude nas.tail-example.ts.net 100.64.0.10
    ssh claude 192.168.1.50
    ssh claude github.com
    # open one other service on a named device pinned to its address
    allow claude devbox.tail-example.ts.net 100.64.0.9 8080
    deny * metrics.cursor.sh
    deny codex ab.chatgpt.com
    # let the box reach this machine's port 3773
    local claude 3773

Every deny rule in `rules/default.rules` cites a public source. A rules file without any `deny` line must include `no-blocklist` (which never disables private-address protection).

---

## GitHub Logins (Key Door)

Agents start without GitHub access through your account. Install GitHub CLI and run `gh auth login` on your desktop, outside the box. Open **GitHub** in BloodBox with **Ctrl+6**.

1. Search by owner or repository. **Refresh** reloads public, private and internal repositories visible to your desktop account.
2. Select the checkbox under the agent and confirm the full repository name. **Access includes pushes** if your account can push. Restart the agent after its first grant.
3. Select a checked box to revoke that grant. **All** means an owner-wide or account-wide grant applies. Manage those grants under **By agent**.

![GitHub repository search and agent permissions with sample repositories](docs/github-repositories.png)

Listing repositories grants no access. If discovery fails, check `gh auth status` on the desktop or use **By agent** to enter a repository URL or `OWNER/PROJECT`. That view also lets you remove grants for repositories that no longer appear in the list.

You can also grant, test and revoke access from a desktop terminal.

```bash
bloodfw allow-login codex github.com repo:OWNER/PROJECT
bloodfw run codex git ls-remote https://github.com/OWNER/PROJECT.git
bloodfw remove-login codex github.com repo:OWNER/PROJECT
```

- Use `'repo:OWNER/*'` for all repositories under an owner.
- Credentials stay outside the box in `bloodfw-login.service`; the agent only sees a loopback bridge on port `18081`.
- Accepts Git discovery, fetch, push and confirmed release creation (128 MiB request/response cap); refuses redirects, ambiguous paths, and unapproved repos.
- Logs every request (time, app, host, repo, method, decision) to `~/.local/state/bloodfw/logins.log`.

### Publish a GitHub release

Install `zenity` on the desktop and sign in to GitHub with `gh` there. The account needs release creation rights. Grant the agent access to the repository in **GitHub** and allow HTTPS to `api.github.com` through the gate. Restart the user login service after upgrading (`systemctl --user restart bloodfw-login.service`).

From the boxed repository, substitute your owner, project and **already pushed** version tag. Check the expected commit before requesting publication.

```sh
tag=v1.2.3
sha=$(git rev-parse --verify "$tag^{commit}") &&
curl --noproxy '*' --fail-with-body --data '' \
  "http://127.0.0.1:18081/github.com/OWNER/PROJECT/releases/$tag/$sha"
```

BloodBox asks on the desktop each time. Check the agent, repository, tag and full commit, then choose **Publish** or **Cancel**. Without a desktop or confirmation, publication is refused. The prompt expires after 60 seconds. After cancellation, wait up to 90 seconds before asking again.

- This creates a published release with GitHub-generated notes. It cannot edit or delete releases, upload assets or send arbitrary API requests. Version tags start with a digit or `v` and a digit, followed by letters, digits, dots, underscores or hyphens. Use a lightweight tag or a single annotated tag pointing to a commit.
- Protect release tags against changes. GitHub resolves existing tags at publication time. BloodBox checks the tag before and after confirmation and again after creation, but a concurrent change can still affect the release. If the response is interrupted or uncertain, check GitHub before retrying. No automatic retry or rollback occurs.
- HTTP 201 returns the release link. Check repository approval for 403, pending requests or tag mismatch for 409, and desktop login, Zenity and gate access for 502. The login log records the tag and commit. A failed verification can log a denial even after GitHub created a release.

---

## SSH & Tailscale Devices

Open **Tailscale** with **Ctrl+5** on the desktop. Select a device, check or uncheck agents, then confirm the change. Removing access affects new SSH connections. Existing sessions stay open.

![Tailscale device permissions showing a pending Codex grant on a sample device](docs/tailscale-permissions.png)

If a device is offline, reconnect it and refresh the list. A boxed agent cannot check the desktop Tailscale service. For SSH, `check_host` reports **CONDITIONAL** when a hostname passes the initial check without a pinned address. If it resolves to a Tailscale address, the agent needs a matching device grant or equivalent pinned rule.

Inside the box, `ssh`, `scp`, and Git over SSH use the firewall.
- `bloodfw allow-device APP DEVICE` pins the device's Tailscale IP and opens SSH (port 22) only.
- Each box gets a filtered, read-only `/etc/ssh/ssh_known_hosts` containing only exact public keys for that app's approved devices—no private keys, `ProxyCommand`, or forwarding rules are imported.
- Every SSH connection must complete a valid SSH handshake (`SSH-2.0` / `SSH-1.99`). If a pinned name resolves to a different IP, the connection is refused (`device-changed`).
- Shield and Strict block SSH to the host machine unless you explicitly open loopback with a `local APP 22` rule.

> **Warning:** Allowing SSH to a device lets the agent run commands on that device with your login. BloodBox cannot inspect traffic inside SSH.

---

## Security Model & Limits

<details>
<summary><strong>What the gate checks, profiles, and known limits (click to expand)</strong></summary>

### Gate Inspection (Shield & Strict)
- **TLS SNI verification:** Internet traffic must start with a valid TLS ClientHello carrying exactly one SNI matching the requested host (`sni-mismatch`, `no-sni`, `bad-tls`, `not-tls`, `hello-too-large`).
- **Bare IPs:** Refused (`ip-needs-rule`) unless explicitly opened with `allow APP IP PORT`.
- **Connection limits:** 15s handshake timeout, 128 open connections per app (384 total), 512 KB buffer per connection, 8 KB max `CONNECT` request.

### Profiles & Environment
- **Strict profile (`claude` and most apps):** Nested user namespaces disabled; Landlock blocks outside Unix sockets and signals. (Leave Claude Code's inner bash sandbox off inside BloodBox.)
- **Relaxed profile (`codex` only):** Allows nested user namespaces and scope-only Landlock so Codex's own inner sandbox can start.
- **Environment isolation:** Starts empty; forwards only terminal/locale/editor, proxy, `BLOODFW_APP`, `T3CODE_*`/`MCP_*`, and that agent's own maker API variables. Never forwards another maker's keys, `LD_*`, `DBUS_*`, `SSH_*`, `GIT_SSH_COMMAND`, or `*_CONFIG_DIR`.
- **Bypass:** `BLOODFW_BYPASS=1 <agent>` skips the firewall from a normal host terminal only; it is stripped and ignored inside the box.

### Still Open and Known Limits
- Telemetry sent to the same hostname as an allowed API cannot be split by hostname; use the app's own opt-out switch.
- The gate inspects connection setup, not encrypted TLS/SSH payloads.
- DNS lookups and connects run sequentially in one loop (up to 5s per address).
- The experimental `bloodfw backstop` nftables output is not installed and should not be loaded.
- Linux only (tested on Omarchy / Arch with Wayland).

</details>

<details>
<summary><strong>Update, rollback, and uninstall instructions</strong></summary>

### Update
Close running agents. From the repository root, save the exact archive for the installed version before updating. This example uses the previous package name. Substitute your actual archive path, including the version and package revision. Stop if the copy fails or the backup already exists.

```bash
previous=packaging/arch/blood-security-box-0.8.0-1-x86_64.pkg.tar.zst
mkdir "$HOME/blood-box-rollback" && cp "$previous" "$HOME/blood-box-rollback/previous.pkg.tar.zst"
```

After updating the source, build and restart. Add `BLOODFW_WINDOW=1` before `makepkg` for the window. Confirm replacement of the old package if prompted.

```bash
(cd packaging/arch && makepkg -sif) && bloodfw-setup --restart
```

### Rollback
Close running agents. Undo the current setup before switching back so the earlier version can recreate its own launcher paths. Repeat any optional setup flags you used, such as `--t3 --mcp`.

```bash
bloodfw-setup --undo &&
  sudo pacman -U "$HOME/blood-box-rollback/previous.pkg.tar.zst" &&
  bloodfw-setup --restart
```

### Remove
```bash
bloodfw-setup --undo
sudo pacman -R blood-box
```
Your rules (`~/.config/bloodfw/rules`), logs (`~/.local/state/bloodfw`), and backups are preserved.

</details>

---

## Build & Test From Source

```bash
blood check
blood test                          # rules, wire parsing, model checks, conformance, MCP, window
scripts/build.sh build              # builds all four binaries into ./build
tests/suite.py --bin build          # end-to-end tests in a sealed box
tests/install_test.py --bin build   # install, update, and remove checks
tests/planted.py                    # 62 planted-bug checks
scripts/check-all.sh                # full release gate
```

### Repository Layout

| Directory | Purpose |
|---|---|
| `policy/` | Rules engine, TLS ClientHello parser, formal proofs |
| `gate/` | Network proxy gate |
| `cli/` | `bloodfw` CLI (`status`, `mode`, `devices`, `allow-login`, `run`) |
| `gui/` | Native Wayland/wgpu desktop window |
| `mcp/` | Read-only MCP server for agents |
| `jail/` | Agent wrappers and compiler wrapper |
| `app/`, `packaging/` | Desktop entry, icons, `bloodfw-setup`, systemd units, Arch PKGBUILD |
| `rules/` | Default telemetry blocklist with cited sources |
| `tests/` | Sealed-box E2E suite, install checks, planted-bug suite |
| `docs/`, `scripts/` | Architecture, logos, screenshots, benchmarks, build scripts |

---

## License

MIT — the same license as the Blood language. See [LICENSE](LICENSE).
