cd "$(dirname "$0")/.."
mkdir -p logs
cat > /tmp/bfw-test.rules <<'R'
mode * shield
mode codex strict
allow codex api.openai.com
deny * *.datadoghq.com
deny * statsig.anthropic.com
R
# Only stop this test's own gate, never a running service.
pkill -f 'bloodfw-gate /tmp/bfw-test.rules' ; sleep 0.3
nohup ./bin/bloodfw-gate /tmp/bfw-test.rules claude=18801 codex=18802 > logs/e2e.jsonl 2> logs/e2e.err &
sleep 1
echo "1 claude api:"; curl -s -o /dev/null -w '%{http_code}\n' -x http://127.0.0.1:18801 https://api.anthropic.com/v1/models
echo "2 claude docs (shield, web allowed):"; curl -s -o /dev/null -w '%{http_code}\n' -x http://127.0.0.1:18801 https://docs.python.org/3/
echo "3 claude telemetry:"; curl -s -o /dev/null -w '%{http_code}\n' -x http://127.0.0.1:18801 https://http-intake.logs.us5.datadoghq.com/api/v2/logs
echo "4 codex docs (strict):"; curl -s -o /dev/null -w '%{http_code}\n' -x http://127.0.0.1:18802 https://docs.python.org/3/
echo "5 codex openai:"; curl -s -o /dev/null -w '%{http_code}\n' -x http://127.0.0.1:18802 https://api.openai.com/v1/models
echo "6 lying SNI:"; echo | timeout 5 openssl s_client -proxy 127.0.0.1:18801 -connect api.anthropic.com:443 -servername http-intake.logs.us5.datadoghq.com 2>&1 | grep -E 'CONNECTED|errno|error|Verify' | head -3
echo "7 reload: block docs.python.org for claude"
echo 'deny claude docs.python.org' >> /tmp/bfw-test.rules; sleep 1.5
curl -s -o /dev/null -w '%{http_code}\n' -x http://127.0.0.1:18801 https://docs.python.org/3/
echo "8 bad rules file keeps old:"; echo 'nonsense line' >> /tmp/bfw-test.rules; sleep 1.5
curl -s -o /dev/null -w '%{http_code}\n' -x http://127.0.0.1:18801 https://api.anthropic.com/v1/models
echo "--- log"; cat logs/e2e.jsonl; echo "--- err"; cat logs/e2e.err
