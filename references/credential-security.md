# 凭据安全模型

> 按需加载：仅在排查凭据存放/保险箱问题时读取；日常使用只看 SKILL.md 的安全红线。

## 存储位置

| 平台 | 路径 | 说明 |
|---|---|---|
| Windows | `%LOCALAPPDATA%\redmine-suite\` | **不用** `%USERPROFILE%`：用户目录常被 OneDrive 同步，密文会被传上云 |
| macOS / Linux | `~/.redmine-suite/` | |
| 覆盖 | 环境变量 `REDMINE_SUITE_HOME` | 重定向到任意目录 |

```
config.json                        非敏感：profiles{url, ca_bundle, verify_tls, default_project, server_tz}
sites/<企业>/rules.json            该企业的必填规则
sites/<企业>/certs/                该企业的客户端证书 / CA
sites/<企业>/cache/                实例级枚举缓存
sites/<企业>/users/<login>/secrets.dat        该用户的 Key（密文/0600）
sites/<企业>/users/<login>/cache/             账号级缓存（查询/角色/项目/成员/工作流观测）
sites/<企业>/users/<login>/rules.personal.json 该用户的个人规则
sites/<企业>/users/<login>/audit.log          该用户的审计（0600，5MB 轮转 .1）
```

## 三层优先级（高 → 低）

1. **环境变量**：`REDMINE_URL` / `REDMINE_API_KEY` / `REDMINE_CA_BUNDLE` / `REDMINE_PROFILE`（只读不写回，给 CI / automation 用）
2. **保险箱** `secrets.dat`（按平台后端加密）
3. **config.json**（仅非敏感字段）

`rmx config show --show-source` 输出每个字段实际来源（`env|vault|file`），排障用。

## 后端实现与安全边界（诚实版）

### Windows DPAPI（默认）

- `ctypes` 调 `crypt32.dll`：`CryptProtectData` / `CryptUnprotectData`，`CRYPTPROTECT_UI_FORBIDDEN`，固定 entropy `b"rmx-suite-v1"`
- **安全边界只有一条**：密文绑定当前 Windows 账号。换账号 / 重装系统 / 拷到别的机器 → 无法解密
- entropy 是硬编码常量，属于**混淆而非加密增强**。不要把「密文」理解为「加密」
- 后果：换机器或重装后需重新 `config init`，这是预期行为，doctor 会明确提示而不是报「认证失败」

### macOS Keychain

- `security add-generic-password -a <profile> -s redmine-suite -w <json> -U`
- 首次访问可能弹 GUI 授权对话框；doctor 检测授权失败

### Linux 回退

- 无 Secret Service 时明文 JSON + 0600
- 首次落盘 stderr 显著告警，doctor 持续标 warn，建议改用 `REDMINE_API_KEY` 环境变量

## API Key 卫生规则

1. **argparse 永不定义 `--api-key` 参数**。入口只有两条：`config init --api-key-stdin`（管道读）或环境变量
2. 任何输出（stdout/stderr/审计）先过 `mask()`：40 位 hex 特征替换为 `***`；`config show` 只显示末 4 位
3. 审计日志 header 全不落盘，只记「是否携带 Key」；`params` 里的 key/password/token 字段替换为 `<removed>`
4. 写操作摘要（确认提示）不含 key

## 威胁边界

| 威胁 | 防护 |
|---|---|
| 同机其他用户读取 | DPAPI 绑定账号；Linux 0600 |
| 文件被拷走 | DPAPI 跨机解不开；Linux 明文无防护（告警中） |
| key 出现在 shell history | stdin 管道输入，不进 argv |
| key 泄漏到日志/聊天 | mask() + 审计脱敏 |
| 凭据目录被云盘同步 | Windows 默认 LOCALAPPDATA；REDMINE_SUITE_HOME 可再挪 |

## 多企业 / 多用户（2.19.0 起，两级目录）

先企业、再用户：一个 Redmine 网址是一个企业，同一企业的证书与实例枚举共用，用户之间互不可见。

```
~/.redmine-suite/
  config.json                     ← profiles.<name>={url,...}（非敏感，所有人的地址都在这）
  sites/
    tsysmart-com-8080-redmine/    ← 企业（由网址折成；换实例就多一个目录）
      rules.json                  ← 该企业的必填规则（工时/流转/建单）
      certs/client.pem            ← 该企业共用证书（CA / mTLS 客户端证书）
      cache/cache-<host>-status.json        ← 实例级枚举：状态/跟踪器/优先级/活动/自定义字段
      users/
        panzhaoguang/             ← 用户（建议用 login 命名）
          secrets.dat             ← 该用户的 API Key（0600；Win DPAPI / mac Keychain 加密）
          cache/                  ← 账号级缓存：查询/角色/项目/人员/成员/工作流观测
          rules.personal.json     ← 该用户的个人规则
          audit.log               ← 该用户的审计（每行带 profile）
        lisi/...
```

- 升级自 2.17/2.18：首次运行自动搬迁，**验证凭据仍能解密**才把旧位置改名 `*.pre-2.18.bak → *.pre-2.19.bak` 保留；失败搬回去继续用旧路径
- 企业规则 `rules.json` 与实例枚举缓存一起上提到企业目录（换实例就是另一份规则）；证书同理，`config.json` 里的 `client_cert`/`client_key`/`ca_bundle` 绝对路径会一起改写
- Linux/无凭据库时仍是**明文 JSON + 0600**，每人一个文件；要更强隔离用独立 OS 账号或独立 `REDMINE_SUITE_HOME`
- 换身份不改文件：命令带 `--profile <login>`；`--as` 是管理员代查，不是换身份
- 删身份：`RMX config rm --profile <名字>` 只删配置与保险箱条目，`sites/<企业>/users/<名字>/` 的缓存/审计会留下，需要时手工删
