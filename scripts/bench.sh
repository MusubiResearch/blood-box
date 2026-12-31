cd "$(dirname "$0")/.."
OUT=logs/bench2.tsv; : > $OUT
t() { date +%s%N; }
URL='https://speed.cloudflare.com/__down?bytes=25000000'
for r in 1 2 3 4 5 6 7 8; do
  d=$(curl -s -m 60 -o /dev/null -w '%{time_total}' "$URL"); echo -e "download\tdirect\t$d" >> $OUT
  g=$(curl -s -m 60 -o /dev/null -w '%{time_total}' -x http://127.0.0.1:18809 "$URL"); echo -e "download\tgate\t$g" >> $OUT
done
for r in 1 2 3 4 5 6; do
  s=$(t); for i in $(seq 1 30); do curl -s -o /dev/null https://api.anthropic.com/v1/models; done; e=$(t); echo -e "30req\tdirect\t$(( (e-s)/1000000 ))" >> $OUT
  s=$(t); for i in $(seq 1 30); do curl -s -o /dev/null -x http://127.0.0.1:18809 https://api.anthropic.com/v1/models; done; e=$(t); echo -e "30req\tgate\t$(( (e-s)/1000000 ))" >> $OUT
done
for r in 1 2 3 4 5 6 7 8; do
  d=$(curl -s -o /dev/null -w '%{time_starttransfer}' https://api.anthropic.com/v1/models); echo -e "ttfb\tdirect\t$d" >> $OUT
  g=$(curl -s -o /dev/null -w '%{time_starttransfer}' -x http://127.0.0.1:18809 https://api.anthropic.com/v1/models); echo -e "ttfb\tgate\t$g" >> $OUT
done
ps -o rss=,pcpu= -p $(pgrep -f 'bin/bloodfw-gate') | sed 's/^/rss_kb_pcpu\t/' >> $OUT
echo DONE >> $OUT
