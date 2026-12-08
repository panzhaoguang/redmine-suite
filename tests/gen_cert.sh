#!/usr/bin/env bash
# 生成自签 CA + leaf 证书，供 TLS 版 mock 测试
# 用法: bash tests/gen_cert.sh [输出目录]     默认 tests/certs
set -euo pipefail
OUT="${1:-$(dirname "$0")/certs}"
mkdir -p "$OUT"
cd "$OUT"

# 1) 自签 CA
openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
  -keyout ca.key -out ca.pem \
  -subj "/CN=rmx-test-ca" \
  -addext "basicConstraints=critical,CA:TRUE" 2>/dev/null

# 2) leaf（含 localhost 与 127.0.0.1 SAN）
cat > leaf.cnf <<EOF
[req]
distinguished_name=dn
req_extensions=ext
[dn]
CN=localhost
[ext]
subjectAltName=DNS:localhost,IP:127.0.0.1
EOF
openssl req -newkey rsa:2048 -nodes -keyout leaf.key -out leaf.csr \
  -subj "/CN=localhost" -config leaf.cnf 2>/dev/null
openssl x509 -req -in leaf.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
  -days 30 -out leaf.pem -extfile leaf.cnf -extensions ext 2>/dev/null

# 3) fullchain（leaf + CA，模拟服务器需发链）
cat leaf.pem ca.pem > fullchain.pem

echo "生成完成: $OUT/{ca.pem, leaf.pem, fullchain.pem}"
echo "服务器用 fullchain.pem + leaf.key；客户端 --ca-bundle ca.pem"
