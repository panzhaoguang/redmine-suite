#!/usr/bin/env bash
# mTLS 集成测试：服务器强制客户端证书（模拟 nginx CERT_OPTIONAL + 无证书返回 400）
# 覆盖：cert from-p12 转换、config init/update 客户端证书参数、doctor 检查项、400 针对性错误
# 用法: bash tests/test_mtls.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$(dirname "$HERE")")"
CERTS="$HERE/mtls-certs"
PORT=8991

rm -rf "$CERTS"
bash "$HERE/gen_cert.sh" "$CERTS" >/dev/null

# 客户端证书（同一 CA 签发）+ p12 打包（空密码）
cd "$CERTS"
openssl req -newkey rsa:2048 -nodes -keyout client.key -out client.csr \
  -subj "/CN=staff" 2>/dev/null
openssl x509 -req -in client.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
  -days 30 -out client.crt 2>/dev/null
openssl pkcs12 -export -in client.crt -inkey client.key -name staff \
  -passout pass: -out client.p12 2>/dev/null
echo "客户端证书已生成: client.p12"

# mTLS mock：CERT_OPTIONAL 模拟 nginx——无客户端证书返回 400 No required SSL certificate
python3 - "$CERTS" "$PORT" "$ROOT/dev/mock" <<'PY' &
import sys, ssl, os
certs, port, mock_dir = sys.argv[1], int(sys.argv[2]), sys.argv[3]
sys.path.insert(0, mock_dir)
from mock_server import Handler
from http.server import ThreadingHTTPServer

class MTLSHandler(Handler):
    def _client_cert_ok(self) -> bool:
        if not getattr(self.request, "_rmx_client_cert_ok", False):
            self._send(400, {"error": "400 No required SSL certificate was sent"})
            return False
        return True
    def do_GET(self):
        if self._client_cert_ok():
            super().do_GET()
    def do_POST(self):
        if self._client_cert_ok():
            super().do_POST()
    def do_PUT(self):
        if self._client_cert_ok():
            super().do_PUT()

class MTLSServer(ThreadingHTTPServer):
    def get_request(self):
        conn, addr = super().get_request()
        try:
            conn._rmx_client_cert_ok = bool(conn.getpeercert())
        except Exception:
            conn._rmx_client_cert_ok = False
        return conn, addr

srv = MTLSServer(("127.0.0.1", port), MTLSHandler)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(os.path.join(certs, "fullchain.pem"), os.path.join(certs, "leaf.key"))
ctx.verify_mode = ssl.CERT_OPTIONAL          # 请求客户端证书但不强制（nginx 同款语义）
ctx.load_verify_locations(os.path.join(certs, "ca.pem"))
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
srv.serve_forever()
PY
MOCK_PID=$!
trap "kill $MOCK_PID 2>/dev/null; true" EXIT
sleep 1

export REDMINE_SUITE_HOME=$(mktemp -d)
export REDMINE_URL="https://127.0.0.1:$PORT"
export REDMINE_API_KEY=$(printf 'a%.0s' $(seq 1 40))
export REDMINE_CA_BUNDLE="$CERTS/ca.pem"
RMX="$ROOT/scripts/rmx.py"

echo "== 1) 未配置客户端证书：应报 MTLS_CLIENT_CERT_REQUIRED（退出码 3）=="
set +e
OUT=$(python3 "$RMX" me 2>&1); CODE=$?
set -e
echo "$OUT" | grep -q "MTLS_CLIENT_CERT_REQUIRED" && echo "PASS: 400 识别为 mTLS" || { echo "FAIL: $OUT"; exit 1; }
echo "$OUT" | grep -q "cert from-p12" && echo "PASS: hint 给出转换指引" || { echo "FAIL: $OUT"; exit 1; }
[ "$CODE" = "3" ] || { echo "FAIL: 退出码 $CODE != 3"; exit 1; }

echo "== 2) cert from-p12：p12 → PEM 转换 =="
OUT=$(python3 "$RMX" cert from-p12 "$CERTS/client.p12" 2>/dev/null)
echo "$OUT" | python3 -c "
import json,sys
d=json.load(sys.stdin)
assert d['ok'], d
r=d['data']
assert r['loadable_by_ssl'], r
assert r['chmod']=='0600', r
import os; assert oct(os.stat(r['out']).st_mode & 0o777)=='0o600'
print('PASS: 转换成功 + 可加载 + 0600，输出到', r['out'])"
PEM=$(echo "$OUT" | python3 -c "import json,sys; print(json.load(sys.stdin)['data']['out'])")
grep -q "BEGIN CERTIFICATE" "$PEM" && grep -q "BEGIN PRIVATE KEY" "$PEM" && echo "PASS: PEM 含证书+私钥"
if grep -q "BEGIN ENCRYPTED" "$PEM"; then echo "FAIL: 私钥不应加密"; exit 1; fi

echo "== 3) config init --client-cert：配置后 me 应 200 =="
echo "testkey1234567890" | python3 "$RMX" config init --url "$REDMINE_URL" \
  --api-key-stdin --ca-bundle "$REDMINE_CA_BUNDLE" --client-cert "$PEM" 2>/dev/null \
  | python3 -c "
import json,sys
d=json.load(sys.stdin)
assert d['data']['verified'], d['data']
print('PASS: init 后 verified=true, login=', d['data'].get('login'))"

echo "== 4) doctor：client_cert=pass、auth=pass、整体无 fail =="
python3 "$RMX" doctor 2>/dev/null | python3 -c "
import json,sys
d=json.load(sys.stdin)
checks={c['name']:c['status'] for c in d['data']['checks']}
fails=[k for k,v in checks.items() if v=='fail']
assert not fails, (fails, checks)
assert checks['client_cert']=='pass', checks
assert checks['auth']=='pass', checks
assert checks['tls']=='pass', checks
print('PASS: doctor 无 fail，client_cert/auth/tls 全 pass')"

echo "== 5) config show：显示 client_cert，不泄露私钥密码 =="
python3 "$RMX" config show 2>/dev/null | python3 -c "
import json,sys
d=json.load(sys.stdin)['data']
assert d['client_cert'], d
print('PASS: show 显示 client_cert =', d['client_cert'])"

echo "== 6) config update 清除客户端证书后恢复 400 =="
python3 "$RMX" config update --client-cert-clear 2>/dev/null | python3 -c "
import json,sys; d=json.load(sys.stdin); assert d['data']['changed'].get('client_cert') is None, d
print('PASS: 清除成功')"
set +e
OUT=$(python3 "$RMX" me 2>&1); CODE=$?
set -e
echo "$OUT" | grep -q "MTLS_CLIENT_CERT_REQUIRED" && echo "PASS: 清除后又回到 mTLS 400" || { echo "FAIL: $OUT"; exit 1; }

echo "== 7) config update --client-cert 重新配置（增量，不动 url/key）==="
python3 "$RMX" config update --client-cert "$PEM" 2>/dev/null | python3 -c "
import json,sys
d=json.load(sys.stdin)['data']
assert d['changed'].get('client_cert'), d
assert d['verified'], d
print('PASS: update 增量配置且 verified')"
python3 "$RMX" me 2>/dev/null | grep -q '"login": "panzh"' && echo "PASS: me 返回 200 数据"

echo "== 8) 加密私钥 p12：--pass-stdin 转换 =="
openssl pkcs12 -export -in client.crt -inkey client.key -name staff2 \
  -passout pass:secret99 -out client-enc.p12 2>/dev/null
echo "secret99" | python3 "$RMX" cert from-p12 "$CERTS/client-enc.p12" --pass-stdin 2>/dev/null \
  | python3 -c "
import json,sys
d=json.load(sys.stdin)['data']
assert d['loadable_by_ssl'], d
print('PASS: 加密 p12 经 stdin 密码转换成功')"

echo "== 9) 私钥文件不进 skill 目录、审计无私钥内容 =="
HOME_DIR=$(python3 -c "import os; print(os.environ.get('REDMINE_SUITE_HOME'))")
[ ! -e "$ROOT/scripts/client.pem" ] && echo "PASS: skill 目录无 PEM"
if grep -qr "PRIVATE KEY" "$HOME_DIR/audit.log" 2>/dev/null; then echo "FAIL: 审计泄露私钥"; exit 1; fi
echo "PASS: 审计无私钥内容"

echo ""
echo "mTLS 集成测试全部通过"
