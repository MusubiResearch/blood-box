#!/bin/sh
# Proves scripts/check-all.sh cannot report success when a step breaks, hangs or does nothing.
# Uses stand-in tools that print what the real ones print, so it is quick.
set -u
cd "$(dirname "$0")/.." || exit 2
w=$(mktemp -d "${TMPDIR:-/var/tmp}/bsb-ca.XXXXXX") || exit 2
trap 'rm -rf "$w"' EXIT
mkdir -p "$w/bin" "$w/home"; real_git=$(command -v git)
units=$(cat */src/*.blood | grep -c '^test "'); core=$(grep -c '^core ' tests/expected.txt); gaps=$(grep -c '^gaps ' tests/expected.txt)
installs=$(grep -c '^def test_' tests/install_test.py)
cat > "$w/bin/blood" <<E
#!/bin/sh
case "\$BREAK" in blood-\$1) exit 1;; silent-\$1) exit 0;; hang-\$1) sleep 30;; window) case "\$*" in *fwgui*) exit 1;; esac;; esac
u=$units; [ "\$BREAK" != skipped-unit ] || u=$((units - 1))
case "\$1" in
  check) echo "ok: check";;
  test) echo "ok listed=0 picked=$units executed=\$u passed=\$u failed=0 skipped=0 refused=0";;
  lint) echo "ok: 0 lint findings";;
  build) [ "\$BREAK" = no-program ] || { printf '#!/bin/sh\n' > "\$4"; chmod +x "\$4"; };;
esac
E
cat > "$w/bin/python3" <<E
#!/bin/sh
case "\$*" in *install_test.py*)
  case "\$BREAK" in install) exit 1;; norun-install) exit 2;; silent-install) exit 0;; hang-install) sleep 30;; esac
  n=$installs; [ "\$BREAK" != fewer-install ] || n=\$((n - 1))
  echo "\$n of \$n install checks passed, 0 failed"; exit 0;;
esac
for half; do :; done
case "\$BREAK" in "\$half") exit 1;; norun-\$half) exit 2;; silent-\$half) exit 0;; hang-\$half) sleep 30;; esac
n=$core; [ "\$half" = core ] || n=$gaps
[ "\$BREAK" != fewer-\$half ] || n=\$((n - 1))
echo "\$n of \$n passed, 0 failed, 0 could not run"
E
cat > "$w/bin/git" <<E
#!/bin/sh
[ "\$BREAK" != git ] || exit 128
[ "\$BREAK \$1" != "secret grep" ] || { echo some/file; exit 0; }
exec $real_git "\$@"
E
printf '#!/bin/sh\nexit 0\n' > "$w/bin/wgpu-clang"
cat > "$w/bin/clang" <<'E'
#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = -o ]; then out=$2; shift 2; else shift; fi
done
[ -z "$out" ] || { printf '#!/bin/sh\n' > "$out"; chmod +x "$out"; }
E
chmod +x "$w/bin/"*
bad=0
one() {
  out=$(BREAK=$1 HOME="$w/home" PATH="$w/bin:$PATH" BLOODFW_GUI_CC="$w/bin/wgpu-clang" TMPDIR="$w" BSB_STEP_SECONDS=2 sh scripts/check-all.sh 2>&1); rc=$?
  said=no; case "$out" in *"All checks passed."*) said=yes;; esac
  if [ "$1" = none ]; then want="0 yes"; else want="1 no"; fi
  if [ "$rc $said" = "$want" ]; then echo "PASS  break=$1"; else echo "FAIL  break=$1 gave exit $rc, success message $said"; echo "$out" | sed 's/^/      /'; return 1; fi
}
# These only mean something while a gap is listed; they come back by themselves with the first new one.
gapcases=""; [ "$gaps" -eq 0 ] || gapcases="gaps norun-gaps silent-gaps fewer-gaps"
for b in none blood-check blood-test blood-lint blood-build silent-check silent-test silent-lint skipped-unit no-program window git secret \
         core norun-core silent-core fewer-core hang-lint hang-core $gapcases \
         install norun-install silent-install fewer-install hang-install; do one "$b" || bad=1; done

# The secret search itself, on a throwaway repository: new files count, unreadable files and git warnings fail, text is never shown.
mkdir -p "$w/repo/scripts"; cp scripts/secrets.sh "$w/repo/scripts/"; mark="ghp""_FAKE$$"
( cd "$w/repo" && git init -q . ) || exit 2
sh "$w/repo/scripts/secrets.sh" > "$w/o1" 2>&1 && echo "PASS  secrets: clean files" || { echo "FAIL  secrets: clean files"; bad=1; }
echo "$mark" > "$w/repo/new.txt"
if sh "$w/repo/scripts/secrets.sh" > "$w/o2" 2>&1 || ! grep -q new.txt "$w/o2" || grep -q "$mark" "$w/o2"; then echo "FAIL  secrets: new file"; bad=1; else echo "PASS  secrets: new file found, text not shown"; fi
rm -f "$w/repo/new.txt"
echo "clean" > "$w/repo/unreadable.txt"; chmod 000 "$w/repo/unreadable.txt"
if sh "$w/repo/scripts/secrets.sh" > "$w/o_unr" 2>&1 || grep -q "no secrets" "$w/o_unr" || ! grep -q "unreadable.txt" "$w/o_unr"; then echo "FAIL  secrets: unreadable file"; bad=1; else echo "PASS  secrets: unreadable file refused"; fi
chmod 644 "$w/repo/unreadable.txt"; rm -f "$w/repo/unreadable.txt"
mkdir -p "$w/repo/sub"; echo clean > "$w/repo/sub/gone.txt"; ( cd "$w/repo" && git add sub/gone.txt ) || exit 2
chmod 000 "$w/repo/sub"
if sh "$w/repo/scripts/secrets.sh" > "$w/o_dir" 2>&1 || grep -q "no secrets" "$w/o_dir"; then echo "FAIL  secrets: locked folder"; bad=1; else echo "PASS  secrets: locked folder refused"; fi
chmod 755 "$w/repo/sub"; rm -f "$w/repo/sub/gone.txt"
sh "$w/repo/scripts/secrets.sh" > "$w/o_gone" 2>&1 && echo "PASS  secrets: deleted, uncommitted file" || { echo "FAIL  secrets: deleted, uncommitted file"; bad=1; }
mkdir -p "$w/warnbin"
cat > "$w/warnbin/git" <<E
#!/bin/sh
if [ "\$1" = grep ]; then echo "warning: simulated git problem" >&2; exit 1; fi
exec $real_git "\$@"
E
chmod +x "$w/warnbin/git"
if PATH="$w/warnbin:$PATH" sh "$w/repo/scripts/secrets.sh" > "$w/o_warn" 2>&1 || grep -q "no secrets" "$w/o_warn" || ! grep -q "simulated git problem" "$w/o_warn"; then echo "FAIL  secrets: git warning"; bad=1; else echo "PASS  secrets: git warning refused"; fi

# The build guard, with a made-up home whose installed command runs through the output folder.
guard() {
  mkdir -p "$w/home/.local/bin" "$w/$1"; echo live > "$w/live"; ln -sfn "$2" "$w/home/.local/bin/bloodfw-gate"; [ -z "$3" ] || ln -sfn "$3" "$w/$1/bloodfw-gate"
  if HOME="$w/home" PATH="$w/bin:$PATH" BREAK=none BLOODFW_GUI_CC="$w/bin/wgpu-clang" sh scripts/build.sh "$w/$1" > "$w/o3" 2>&1 || ! grep -q refusing "$w/o3" || [ "$(cat "$w/live")" != live ]; then echo "FAIL  build guard: $1"; bad=1; else echo "PASS  build guard: $1"; fi
}
guard direct "$w/direct/bloodfw-gate" ""
guard chained "$w/chained/bloodfw-gate" "$w/live"
mkdir -p "$w/way"; ln -sfn "$w/two-steps/bloodfw-gate" "$w/way/x"; guard two-steps "$w/way/x" ""
guard cross-name "$w/cross-name/bloodfw" ""
rm -f "$w/home/.local/bin/bloodfw-gate"
mkdir -p "$w/nonempty"; echo keep > "$w/nonempty/existing.txt"
if HOME="$w/home" PATH="$w/bin:$PATH" BREAK=none BLOODFW_GUI_CC="$w/bin/wgpu-clang" sh scripts/build.sh "$w/nonempty" > "$w/o4" 2>&1 || ! grep -q refusing "$w/o4" || [ "$(cat "$w/nonempty/existing.txt")" != keep ]; then echo "FAIL  build guard: non-empty folder"; bad=1; else echo "PASS  build guard: non-empty folder"; fi
if ! HOME="$w/home" PATH="$w/bin:$PATH" BREAK=none BLOODFW_GUI_CC="$w/bin/wgpu-clang" sh scripts/build.sh "$w/fresh" > "$w/o5" 2>&1 || ! grep -qx "built 5 programs" "$w/o5"; then echo "FAIL  build guard: fresh folder"; bad=1; else echo "PASS  build guard: fresh folder"; fi
exit $bad
