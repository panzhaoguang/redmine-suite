# CA 证书与 TLS 排障

> 按需加载：仅在证书链/SAN/代理/mTLS 报错时读取；正常连接不需要。

## 目录

- 配置
- 双向 TLS（mTLS）/ 客户端证书
- 常见错误与处置（自签内网高频）
- doctor 检查项
- 生成自签测试证书（dev/tests/gen_cert.sh）

## 配置

```bash
# 指定 CA bundle（PEM 文件，可含证书链）
echo <key> | py -3 scripts/rmx.py config init --url https://redmine.corp.cn --ca-bundle C:\certs\corp-ca.pem --api-key-stdin
```

- `ca_bundle` 支持文件或目录；未配置时用系统信任库（有 certifi 用 certifi）
- 实现：`ssl.create_default_context(cafile=...)` → `urllib.request.urlopen(req, context=ctx)`
- `verify_tls` 默认 `true`；关闭它需要 `config init --no-verify-tls` 且交互确认 `yes`，**每次**请求都记审计。doctor 会把它标为 fail

## 双向 TLS（mTLS）/ 客户端证书

部分站点（常见：前置 nginx 强制 mTLS）要求客户端出示证书，否则一律返回
`400 No required SSL certificate was sent`。这**不是** CA 问题、也不是 API Key 问题——`ca_bundle` 只解决「验证服务器」，客户端证书解决「证明自己」。

### 配置步骤（推荐：一条命令）

```bash
rmx mtls D:\Downloads\user.p12 --yes      # p12 → PEM → 挂载 profile → 认证验证
rmx mtls D:\Downloads\user.p12 --dry-run # 预览：不写 PEM、不改配置
# 有密码: echo <密码> | rmx mtls xxx.p12 --pass-stdin --yes
rmx doctor                               # client_cert 应 pass，auth 应恢复 200
```

`mtls` 专用于「前置网关强制双向 TLS + 客户端证书以 p12/pfx 提供」这一类站点，自动处理两个固定坑：

- Windows 导出的 p12 常用 RC2-40 加密，openssl 3.x 默认报 `unsupported`：先常规转换，命中特征自动回退 `-legacy`，**无需 `--legacy` 或手工判断算法**；
- Git for Windows 的 openssl 3.x 需 `OPENSSL_MODULES` 才能加载 legacy provider：从 `openssl.exe` 位置自动推导，无需 `export`。

输出 PEM 默认落在 `<配置目录>\certs\client.pem`（Windows `%LOCALAPPDATA%\redmine-suite\certs\`），0600、证书+私钥同文件，写入 profile 的 `client_cert`，不动 url/key。

**分步做法**（需要自定义 PEM 路径时用，`cert from-p12` 同样自动识别老算法）：

```bash
rmx cert from-p12 D:\Downloads\user.p12 --out <自定义.pem>
rmx config update --client-cert <自定义.pem> --yes
# 加密私钥再补一条（密码存保险箱，不进 config.json）:
# echo <证书密码> | rmx config update --client-cert-pass-stdin
```

**API Key 混入控制字符**（另一类 400）：若带 Key 的请求返回 `400 Bad Request` 且 `Content-Length: 0`、不带 Key 反而正常返回 `401 WWW-Authenticate: Basic realm="Redmine API"`，通常是输入渠道混入了 `0x16`（bash `read -s` 下按 Ctrl+V）。`config init` / `config update --api-key-stdin` 会自动剔除并报告 `key_sanitized`。

### 键与来源（三层优先级，与 CA 相同）

| 键 | 说明 | 来源 |
|---|---|---|
| `client_cert` | PEM 路径（须含 `BEGIN CERTIFICATE`；私钥可同文件） | config.json < 环境变量 `REDMINE_CLIENT_CERT` |
| `client_key` | 私钥 PEM 路径（`client_cert` 已含私钥时省略） | config.json < 环境变量 `REDMINE_CLIENT_KEY` |
| `client_cert_password` | 加密私钥的密码 | **保险箱（DPAPI/Keychain）**或环境变量 `REDMINE_CLIENT_CERT_PASSWORD`；**绝不写 config.json** |

### 私钥保护红线

- 私钥 PEM 权限 0600，由 `cert from-p12` 自动设置；`validate_profile` 对权限过宽标 warn
- **不得**把私钥 PEM 放进 skill 目录、代码仓库、审计日志、聊天记录
- 证书密码与 API Key 同等对待：只走 stdin / 环境变量 / 保险箱，`config show` 只显示 `***`
- 诊断用的临时 PEM 用完即删

### 环境陷阱

- **Git Bash 的 MSYS 路径转换**：`raw --path /users/current.json` 中 `/users` 会被改写成
  `C:/.../PortableGit/users`，造成**假的 400**。验证真实响应用 Python 直连或 PowerShell，别据此误判
- nginx 返回 `400 No required SSL certificate was sent` = 客户端证书没带上；
  `400 The SSL certificate error` = 带了但被网关拒绝（CA 不对/过期）
- Python `ssl` 不支持 PKCS#12，所以配置必须指向 PEM；p12→PEM 是一次性步骤

## 常见错误与处置（自签内网高频）

### 1. 证书链不完整（最常见）

现象：浏览器能打开、Python 直接 `SSLCertVerificationError`。服务器没发中间证书。
处置：向管理员要 **fullchain**（服务器证书 → 中间 → 根，PEM 按此顺序拼接），配到 `--ca-bundle`。

### 2. CN/SAN 不匹配

现象：用 IP 访问但证书签的是域名（或反之）。
处置：改用证书里的域名访问；或重新签发含 IP SAN 的证书。

### 3. 公司代理 MITM

现象：设置了 `HTTPS_PROXY`，代理重签证书。
处置：把公司根 CA 追加进 `ca-bundle.pem`。doctor 检测到 `HTTPS_PROXY` 会提示。

### 4. 系统时间偏差

现象：`notBefore` 未生效 / 已过期。
处置：校准系统时间（doctor 对比响应 Date 头，偏差 >5 分钟标 warn）。

### 5. 把关闭校验当解决方案

不要。`--no-verify-tls` 只应在隔离测试环境临时使用。它是审计与 doctor 的持续告警对象。

## doctor 检查项

`rmx doctor` 输出 `checks[]`，每项 `{name, status: pass|warn|fail, detail, hint}`，整体 exit 0：

| 检查 | 内容 |
|---|---|
| config | profile 合法性、ca_bundle / client_cert / client_key 文件存在可读、私钥权限 |
| credential | 后端类型 + 解密结果（不回显 key） |
| dns | 域名解析 |
| tls | 裸 TLS 握手、证书链、notAfter、SAN 摘要（配了客户端证书则握手一并带上） |
| client_cert | 已配置：文件可读 + 证书链可被 Python ssl 加载；未配置：warn（单向 TLS 可忽略） |
| auth | `/users/current.json` 认证；400 且 "No required SSL certificate" 时给 mTLS 修复指引 |
| permission | `/users.json` 权限探测（403 = 非管理员，降级提示） |
| api_enabled | REST API 是否启用（406 识别） |
| version | `/admin/info.json` → 失败回退首页 footer 正则 |
| clock | 服务器时间偏差 |
| proxy | HTTPS_PROXY 检测 |
| tls_verify | https + verify_tls=false 标 fail |

## 生成自签测试证书（dev/tests/gen_cert.sh）

沙箱/CI 验证用：生成自签 CA + leaf，起 TLS 版 mock server 走完整链路。见 `dev/tests/gen_cert.sh`；
mTLS 版（服务器强制客户端证书、p12 转换、doctor 检查项）见 `dev/tests/test_mtls.sh`。
