#!/bin/sh
# Lays out a finished build the way the package installs it. ROOT is the folder that becomes /usr's parent.
#   scripts/stage.sh BUILD ROOT
# The window is included only if BUILD holds bloodfw-gui.
set -eu
cd "$(dirname "$0")/.."
build=$1; usr=$2/usr
lib=$usr/lib/blood-box; share=$usr/share/blood-box; doc=$usr/share/doc/blood-box
# Programs live in lib/blood-box; bin holds links to them. Nothing is copied into a user's home.
# Launchers and shell lines written before the rename still point at the old folder.
mkdir -p "$usr/lib"; ln -sfn blood-box "$usr/lib/blood-security-box"
link() { mkdir -p "$usr/bin"; ln -sfn "../lib/blood-box/bin/$1" "$usr/bin/$1"; }
for name in bloodfw bloodfw-gate bloodfw-mcp; do
  install -Dm755 "$build/$name" "$lib/bin/$name"
  link "$name"
done
install -Dm755 "$build/bloodfw-box-exec" "$lib/bin/bloodfw-box-exec"
install -Dm755 app/bloodfw-login "$lib/bin/bloodfw-login"
install -Dm644 packaging/arch/bloodfw-login.service "$usr/lib/systemd/user/bloodfw-login.service"
install -Dm755 app/bloodfw-setup "$usr/bin/bloodfw-setup"
for name in claude codex t3-claude t3-codex; do install -Dm755 "jail/wrap/$name" "$lib/wrap/$name"; done
install -Dm644 rules/default.rules "$share/default.rules"
install -Dm644 packaging/arch/bloodfw-gate.service "$usr/lib/systemd/user/bloodfw-gate.service"
install -Dm644 LICENSE "$usr/share/licenses/blood-box/LICENSE"
install -Dm644 README.md "$doc/README.md"
if [ -e "$build/bloodfw-gui" ]; then
  install -Dm755 "$build/bloodfw-gui" "$lib/bin/bloodfw-gui"
  link bloodfw-gui
  install -Dm644 app/blood-firewall.desktop "$usr/share/applications/blood-firewall.desktop"
  install -Dm644 app/blood-firewall.svg "$usr/share/icons/hicolor/scalable/apps/blood-firewall.svg"
  for f in app/logos/*.png app/logos/README.md; do install -Dm644 "$f" "$share/logos/$(basename "$f")"; done
fi
