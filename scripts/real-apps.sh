cd "$(dirname "$0")/.."
export XDG_RUNTIME_DIR=/run/user/$(id -u)
pkill -f "bloodfw-gate /tmp/bsb-" ; sleep 0.3
cp rules/default.rules /tmp/bsb-real.rules
export BLOODFW_RULES=/tmp/bsb-real.rules BLOODFW_LOG=$PWD/logs/real.jsonl
: > logs/real.jsonl
D=$XDG_RUNTIME_DIR/bloodfw
nohup ./bin/bloodfw-gate /tmp/bsb-real.rules claude=unix:$D/claude.sock codex=unix:$D/codex.sock >> logs/real.jsonl 2> logs/real.err &
sleep 0.5
export PATH=$HOME/.local/bin:$PATH
echo "=== claude"; time timeout 100 ./bin/bloodfw run claude claude -p "Reply with the single word: hi" 2>&1 | tail -5
echo "=== log"; cat logs/real.jsonl
echo "deny codex ab.chatgpt.com" >> /tmp/bsb-real.rules; sleep 1.5
grep -E 'analytics|otel|metrics_exporter|statsig' ~/.codex/config.toml 2>/dev/null | head
L=$(wc -l < logs/real.jsonl)
R=$PWD; cd /tmp && S=$(date +%s%N); timeout 100 $R/bin/bloodfw run codex codex exec --skip-git-repo-check "Reply with the single word: hi" 2>&1 | tail -3; E=$(date +%s%N); echo "took $(( (E-S)/1000000 )) ms"
cd $R; tail -n +$((L+1)) logs/real.jsonl | grep -v '"host":"chatgpt.com"' | cut -c1-150
