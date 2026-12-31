#!/bin/sh
# Regression: a big upload to a slow server must not break the tunnel (bug seen 2026-12-29: Claude ECONNRESET on ~1.5 MB requests).
cd "$(dirname "$0")/.."
cat > /tmp/bfw-slow.py <<'P'
import socket,time
s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(("127.0.0.1",18899)); s.listen(5)
c,_=s.accept(); n=0; time.sleep(1.0)
while n<3000000:
    d=c.recv(65536)
    if not d: break
    n+=len(d); time.sleep(0.02)
c.sendall(b"got %d\n"%n); c.close()
P
cat > /tmp/bfw-cl.py <<'P'
import socket
s=socket.create_connection(("127.0.0.1",18878))
s.sendall(b"CONNECT 127.0.0.1:18899 HTTP/1.1\r\n\r\n")
r=b""
while b"\r\n\r\n" not in r: r+=s.recv(100)
s.settimeout(20); s.sendall(b"x"*3000000); print(s.recv(100).decode().strip())
P
printf 'mode * shield\nlocal t 18899\n' > /tmp/bfw-bp.rules
python3 /tmp/bfw-slow.py & SP=$!; sleep 0.3
./bin/bloodfw-gate /tmp/bfw-bp.rules t=18878 >/dev/null 2>&1 & GP=$!; sleep 0.4
out=$(timeout 25 python3 /tmp/bfw-cl.py 2>&1); kill $GP $SP 2>/dev/null
[ "$out" = "got 3000000" ] && echo "PASS backpressure" || { echo "FAIL backpressure: $out"; exit 1; }
