cd "$(dirname "$0")/.."
# Uses its own runtime folder so it never touches a running Blood Firewall service.
export XDG_RUNTIME_DIR=$(mktemp -d /tmp/bsb-rt.XXXXXX); chmod 700 $XDG_RUNTIME_DIR; pkill -f "bloodfw-gate /tmp/bsb-jail"; sleep 0.3
mkdir -p logs; [ -f /tmp/bsb-jail.rules ] || cp rules/default.rules /tmp/bsb-jail.rules
export BLOODFW_RULES=/tmp/bsb-jail.rules BLOODFW_LOG=$PWD/logs/jail.jsonl
D=$XDG_RUNTIME_DIR/bloodfw; mkdir -p $D
pgrep -f 'bloodfw-gate /tmp/bsb-jail' >/dev/null || (nohup ./bin/bloodfw-gate /tmp/bsb-jail.rules claude=unix:$D/claude.sock codex=unix:$D/codex.sock >> logs/jail.jsonl 2>> logs/jail.err &)
sleep 0.5
./bin/bloodfw mode claude shield; ./bin/bloodfw mode codex strict
./bin/bloodfw status
echo "--- run claude jail: curl via app proxy env"
./bin/bloodfw run claude sh -c 'curl -s -o /dev/null -w "api %{http_code}\n" https://api.anthropic.com/v1/models; curl -s -o /dev/null -w "web %{http_code}\n" https://docs.python.org/3/; curl -s -m 4 --noproxy "*" -o /dev/null -w "bypass %{http_code}\n" https://api.anthropic.com/'
echo "--- codex strict: web blocked"
./bin/bloodfw run codex curl -s -o /dev/null -w "codex web %{http_code}\n" https://docs.python.org/3/
echo "--- switch claude offline, wait 1.5s"
./bin/bloodfw mode claude offline; sleep 1.5
./bin/bloodfw run claude curl -s -o /dev/null -w "claude offline api %{http_code}\n" https://api.anthropic.com/v1/models
./bin/bloodfw mode claude shield
./bin/bloodfw status
echo "--- no socket app"; ./bin/bloodfw run grok true; echo rc=$?
tail -3 logs/jail.err
echo "--- isolation: claude jail sees only its socket"
./bin/bloodfw run claude ls $D
pkill -f "bloodfw-gate /tmp/bsb-jail"; rm -rf "$XDG_RUNTIME_DIR"
