#!/bin/sh
# Everything a release must pass. Touches nothing outside its own temporary folder.
# A step passes only if it exits 0 AND prints proof that the work was done. Anything else, including a
# missing tool, a skipped test or a step that takes too long, ends in a non-zero exit and no success message.
#   scripts/check-all.sh
set -u
cd "$(dirname "$0")/.." || exit 2
work=$(mktemp -d "${TMPDIR:-/var/tmp}/bsb-check.XXXXXX") || exit 2
trap 'rm -rf "$work"' EXIT
export TMPDIR="$work"
limit=${BSB_STEP_SECONDS:-300}
failed=""
# report NAME EXIT LOG PROOF: PROOF is a pattern for a whole line that must be in the log
report() {
  if [ "$2" -eq 0 ] && grep -qxE "$4" "$3"; then echo "PASS  $1"; return; fi
  if [ "$2" -eq 0 ]; then echo "FAIL  $1 (no proof that it ran)"; elif [ "$2" -eq 124 ]; then echo "FAIL  $1 (took over $limit s)"; else echo "FAIL  $1 (exit $2)"; fi
  tail -n 40 "$3" | sed 's/^/      /'; failed="$failed $1,"
}
step() {
  name=$1; proof=$2; shift 2
  timeout -k 5 "$limit" "$@" > "$work/log" 2>&1; report "$name" $? "$work/log" "$proof"
}
count() { grep -c "^$1 " tests/expected.txt; }
# The number of unit tests written down in the code must be the number that ran and passed.
units=$(cat policy/src/*.blood gate/src/*.blood cli/src/*.blood gui/src/*.blood mcp/src/*.blood | grep -c '^test "')
[ "$units" -gt 0 ] || { echo "NOT READY. No unit tests found."; exit 1; }
step "blood check" "ok: check.*"  blood check
step "blood test"  "ok .*executed=$units passed=$units failed=0 skipped=0 refused=0"  env BLOOD_NO_VERDICT_CACHE=1 blood test
step "lint"        "ok: 0 lint findings" blood lint
step "release approval" "OK" python3 -B tests/release_test.py
step "secrets"     "no secrets in [1-9][0-9]* files" sh scripts/secrets.sh
step "build"       "built 5 programs" scripts/build.sh "$work/out"
# Install, update and remove, in made-up homes. Every check written down in the file must have run.
installs=$(grep -c '^def test_' tests/install_test.py)
[ "$installs" -gt 0 ] || { echo "NOT READY. No install checks found."; exit 1; }
step "install"     "$installs of $installs install checks passed, 0 failed" python3 -B tests/install_test.py --bin "$work/out"
# Every test has its own sealed network, so the two halves can run at the same time.
# tests/suite.py stops if a test and tests/expected.txt disagree, so a gap cannot hide by being left off the list.
ng=$(count gaps); jobs=6; [ "$ng" -eq 0 ] || jobs=4
timeout -k 5 "$limit" python3 -B tests/suite.py --bin "$work/out" --jobs "$jobs" core > "$work/core" 2>&1 & core=$!
if [ "$ng" -gt 0 ]; then
  timeout -k 5 "$limit" python3 -B tests/suite.py --bin "$work/out" --jobs 4 gaps > "$work/gaps" 2>&1 & gaps=$!
fi
n=$(count core); wait "$core"; report "end-to-end" $? "$work/core" "$n of $n passed, 0 failed, 0 could not run"
if [ "$ng" -gt 0 ]; then
  wait "$gaps"; report "known gaps closed" $? "$work/gaps" "$ng of $ng passed, 0 failed, 0 could not run"
else echo "PASS  known gaps closed (none are listed)"; fi
[ -z "$failed" ] || { echo; echo "NOT READY. Failed:${failed%,}"; exit 1; }
echo; echo "All checks passed."
