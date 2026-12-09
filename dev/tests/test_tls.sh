#!/usr/bin/env bash
# TLS 集成测试：自签证书 + HTTPS mock + ca_bundle 校验
# 用法: bash tests/test_tls.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$(dirname "$HERE")")"
CERTS="$HERE/certs"
PORT=8990

bash "$HERE/gen_cert.sh" "$CERTS" >/dev/null

# TLS mock：把 mock_server 套上 ssl
python3 - "$CERTS" "$PORT" "$ROOT/dev/mock" <<'PY' &
import sys, ssl, os
certs, port, mock_dir = sys.argv[1], int(sys.argv[2]), sys.argv[3]
sys.path.insert(0, mock_dir)
from mock_server import Handler
from http.server import ThreadingHTTPServer
srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(os.path.join(certs, "fullchain.pem"), os.path.join(certs, "leaf.key"))
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
srv.serve_forever()
PY
MOCK_PID=$!
trap "kill $MOCK_PID 2>/dev/null" EXIT
sleep 1

export REDMINE_SUITE_HOME=$(mktemp -d)
export REDMINE_URL="https://127.0.0.1:$PORT"
export REDMINE_API_KEY=$(printf 'a%.0s' $(seq 1 40))
RMX="$ROOT/scripts/rmx.py"

echo "== 1) 不给 CA：应报 TLS 错（退出码 4，不静默降级）=="
set +e
OUT=$(python3 "$RMX" me 2>&1); CODE=$?
set -e
echo "$OUT" | grep -q "无法连接\|CERTIFICATE\|SSL" && echo "PASS: 报证书错误" || { echo "FAIL: $OUT"; exit 1; }
[ "$CODE" = "4" ] || { echo "FAIL: 退出码 $CODE != 4"; exit 1; }

echo "== 2) 给 CA：应成功 =="
export REDMINE_CA_BUNDLE="$CERTS/ca.pem"
OUT=$(python3 "$RMX" me 2>/dev/null)
echo "$OUT" | grep -q '"login": "panzh"' && echo "PASS: ca_bundle 生效" || { echo "FAIL: $OUT"; exit 1; }

echo "== 3) doctor tls 项 pass =="
OUT=$(python3 "$RMX" doctor 2>/dev/null)
echo "$OUT" | python3 -c "
import json,sys
d=json.load(sys.stdin)
checks={c['name']:c['status'] for c in d['data']['checks']}
assert checks.get('tls')=='pass', checks
print('PASS: doctor tls=pass')"

echo "TLS 集成测试全部通过"
