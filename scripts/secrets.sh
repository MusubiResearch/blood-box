#!/bin/sh
# Looks for secret-looking text in every file Git tracks or would add. Prints file names only, never the text.
set -u
cd "$(dirname "$0")/.." || exit 2
tmp=$(mktemp -d "${TMPDIR:-/var/tmp}/bsb-sec.XXXXXX") || exit 2
trap 'rm -rf "$tmp"' EXIT

git ls-files --cached --others --exclude-standard > "$tmp/files" 2> "$tmp/err"; rc=$?
if [ "$rc" -ne 0 ] || [ -s "$tmp/err" ]; then
  echo "cannot list files (git exit $rc)"
  [ ! -s "$tmp/err" ] || cat "$tmp/err"
  exit 2
fi
n=$(wc -l < "$tmp/files"); n=$((n + 0))
[ "$n" -gt 0 ] || { echo "cannot list files"; exit 2; }

unreadable=0
while IFS= read -r f; do
  # Deleted but not committed yet: nothing to scan. Only when its folder can be read, so a locked folder still fails.
  d=$(dirname "$f")
  if [ ! -e "$f" ] && [ ! -L "$f" ] && { [ ! -e "$d" ] || { [ -r "$d" ] && [ -x "$d" ]; }; }; then continue; fi
  if [ ! -r "$f" ]; then
    echo "cannot read file: $f"
    unreadable=1
  fi
done < "$tmp/files"
[ "$unreadable" -eq 0 ] || exit 2

git grep -l --untracked -I -E '(sk-ant-[A-Za-z0-9]|ghp_[A-Za-z0-9]|github_pat_[A-Za-z0-9]|BEGIN [A-Z ]*PRIVATE KEY)' > "$tmp/found" 2> "$tmp/err"; rc=$?
if [ -s "$tmp/err" ]; then
  echo "the search reported warnings or errors (git exit $rc):"
  cat "$tmp/err"
  exit 2
fi
[ "$rc" -ne 0 ] || { echo "secret-looking text in:"; cat "$tmp/found"; exit 1; }
[ "$rc" -eq 1 ] || { echo "the search failed (git exit $rc)"; exit 2; }
echo "no secrets in $n files"
