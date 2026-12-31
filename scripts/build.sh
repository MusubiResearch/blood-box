#!/bin/sh
# Build every program into OUT (default: build/). Never into bin/: an installed firewall may link to it.
#   scripts/build.sh [OUT]
# BSB_WINDOW=0 leaves out the window (it needs wgpu-native). BSB_BUILD_FLAGS goes to `blood build`.
set -eu
cd "$(dirname "$0")/.."
out=${1:-build}
if [ -e "$out" ] || [ -L "$out" ]; then
  [ -d "$out" ] || { echo "build: refusing, $out is not a directory" >&2; exit 1; }
  [ -z "$(ls -A "$out")" ] || { echo "build: refusing, $out is not empty" >&2; exit 1; }
fi
mkdir -p "$out"; out=$(cd "$out" && pwd -P)
[ "$out" != "$(pwd -P)/bin" ] || { echo "build: refusing to write into bin/, the live install may use it" >&2; exit 1; }
# Follow every installed command link by link. No stop on the way may pass through OUT, under any name.
for name in bloodfw bloodfw-gate bloodfw-mcp bloodfw-gui; do
  for d in "$HOME/.local/bin" /usr/bin /usr/local/bin; do
    at="$d/$name"; hops=0
    # Also when the target file is not there yet: a link pointing into OUT counts.
    while [ -d "$(dirname "$at")" ]; do
      dir=$(cd "$(dirname "$at")" && pwd -P) || { echo "build: cannot follow $d/$name" >&2; exit 1; }
      at="$dir/$(basename "$at")"
      case "$at" in
        "$out"|"$out"/*) echo "build: refusing, $d/$name runs from $out" >&2; exit 1 ;;
      esac
      [ -L "$at" ] || break
      hops=$((hops + 1)); [ "$hops" -le 40 ] || { echo "build: $d/$name is a loop of links" >&2; exit 1; }
      next=$(readlink "$at") || { echo "build: cannot read the link $at" >&2; exit 1; }
      case "$next" in /*) at=$next;; *) at="$dir/$next";; esac
    done
  done
done
flags=${BSB_BUILD_FLAGS:-}
blood build gate.main $flags -o "$out/bloodfw-gate"
blood build bloodfw.main $flags -o "$out/bloodfw"
blood build fwmcp.main $flags -o "$out/bloodfw-mcp"
cc_c=${BLOOD_CC:-$(command -v clang)}
"$cc_c" -O2 -Wall -Wextra -Werror -o "$out/bloodfw-box-exec" jail/bloodfw-box-exec.c
programs="bloodfw bloodfw-gate bloodfw-mcp bloodfw-box-exec"
if [ "${BSB_WINDOW:-1}" != 0 ]; then
  # The window needs wgpu-native and the wrapper in jail/wgpu-clang, next to clang.
  cc=${BLOODFW_GUI_CC:-$(dirname "${BLOOD_CC:-$(command -v clang)}")/wgpu-clang}
  [ -x "$cc" ] || { echo "build: the window needs $cc (see jail/wgpu-clang)" >&2; exit 1; }
  BLOOD_CC=$cc blood build fwgui.main $flags -o "$out/bloodfw-gui"
  programs="$programs bloodfw-gui"
fi
n=0
for name in $programs; do
  [ -s "$out/$name" ] && [ -x "$out/$name" ] || { echo "build: $name did not come out" >&2; exit 1; }
  n=$((n + 1))
done
echo "built $n programs"
