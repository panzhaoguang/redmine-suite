# 安装指南（Windows / Linux / macOS 通用）

`redmine-suite` 的核心是一个**零依赖独立程序** `scripts/rmx.py`（纯 Python 标准库）。安装器 `install.py` 同样零依赖，三平台统一行为。

装到 skills 目录是为了让 Agent 自动触发；**任何平台也可不装 skills 目录**，把套件拷到任意位置直接 `python3 rmx.py ...`，配置与凭据在用户目录（不在套件内），换宿主不用重配。

## 一键安装

三个入口等价，都调用同一个 `install.py`，按平台选顺手的：

| 平台 | 命令 |
|---|---|
| **Windows** | `powershell -ExecutionPolicy Bypass -File install.ps1` |
| **Linux / macOS** | `bash install.sh` |
| **任意（含无脚本时）** | `python3 install.py` |

脚本自动做：找 Python（≥3.9）→ 探测 skills 目录 → 备份旧版（时间戳）→ 复制到临时目录并校验 → 原子替换。失败自动回滚。

### 安装到自定义目录

默认探测顺序：环境变量 `CODEBUDDY_SKILLS_DIR` → `~/.codebuddy/skills` → `~/.workbuddy/skills`（都不存在时创建 `~/.codebuddy/skills`）。覆盖方式：

```bash
# Linux / macOS
bash install.sh --skills-dir /path/to/skills
# Windows
powershell -ExecutionPolicy Bypass -File install.ps1 -SkillsDir C:\path\to\skills
# 或环境变量（所有平台通用）
export CODEBUDDY_SKILLS_DIR=/path/to/skills && python3 install.py
```

### 预览与确认

```bash
python3 install.py --dry-run          # 只看会做什么，不写文件
python3 install.py --yes              # 非交互直接装（覆盖前不询问）
python3 install.py --no-backup        # 不备份旧版（默认会备份）
python3 install.py --json             # 输出安装计划 JSON（仅预览元数据）
```

## 首次配置（两步）

**交互终端**：`py -3 ...redmine-suite\scripts\rmx.py setup`（Windows）/ `python3 .../redmine-suite/scripts/rmx.py setup`（Linux/macOS），按向导输入地址与 API Key。

**由 Agent 引导 / 非交互**（API Key 在 Redmine「我的账号」页右侧获取，走管道不进命令行）：

```bash
echo <你的APIKey> | python3 rmx.py config init --url https://<Redmine地址> --api-key-stdin
# 自签/企业 CA 追加: --ca-bundle <ca.pem 路径>

python3 rmx.py doctor          # 无 fail 再干活
python3 rmx.py prefs refresh   # 缓存项目列表
```

Key 会由程序自动清除混入的控制字符（如 bash `read -s` 下按 Ctrl+V 产生的 `0x16`，它会让 nginx 返回 400 空响应体），并在 `key_sanitized` 中报告清除了几个，不会静默改写。

**mTLS / 客户端证书**（报 `400 No required SSL certificate was sent` 时才需要，一条命令）：

```bash
python3 rmx.py mtls D:\Downloads\user.p12 --yes      # 转换 + 挂载 + 认证验证，一步完成
python3 rmx.py mtls D:\Downloads\user.p12 --dry-run  # 预览（不写文件、不改配置）
# 有密码: echo <密码> | python3 rmx.py mtls xxx.p12 --pass-stdin --yes
python3 rmx.py doctor
```

`mtls` 自动识别 Windows 导出的 RC2/3DES 老算法 p12 并回退 `-legacy`，自动补 `OPENSSL_MODULES`，无需手工加参数或 export。分步转换仍可用 `cert from-p12`（同样自动识别老算法）：

```bash
python3 rmx.py cert from-p12 D:\Downloads\user.p12
python3 rmx.py config update --client-cert <配置目录>\certs\client.pem --yes
```

Agent 接入协议：`rmx setup` 非 TTY 时返回 `needs_config` + `agent_guide`（要收集的字段、写入命令、验证命令），Agent 按此引导用户即可。详见 `SKILL.md` 第 1 节。

## 配置变更（随时）

```bash
python3 rmx.py config update                      # 交互式：逐项问答，回车保持不变
python3 rmx.py config update --url https://新地址
python3 rmx.py config update --ca-bundle /path/ca.pem
echo <新KEY> | python3 rmx.py config update --api-key-stdin
# 客户端证书: --client-cert <pem> / --client-cert-clear 清除 / --client-cert-pass-stdin 存密码（进保险箱）
```

配置与凭据数据：Windows `%LOCALAPPDATA%\redmine-suite\`（或 `%USERPROFILE%\.redmine-suite\`）、macOS/Linux `~/.redmine-suite/`。个人偏好（常用项目/别名/快捷指令）在同目录 `prefs.json`——都是用户级数据，不随套件分发，换机器需重新 `setup`（密文绑定本机账号，拷走也解不开）。

## 卸载

```bash
python3 install.py --uninstall        # 删套件目录；用户数据 ~/.redmine-suite 保留
bash install.sh --uninstall           # 等价
powershell ... install.ps1 -Uninstall # Windows
```

需要同时清除凭据/偏好时，手动删除用户目录下的 `redmine-suite`（Windows 在 `%LOCALAPPDATA%` 或 `%USERPROFILE%`）。

## 定时简报（可选，需宿主支持定时任务）

对支持定时任务的 Agent 说：

> 每天早上 9 点把 Redmine 简报发给我

AI 会创建定时任务，prompt 调 `digest daily --md`（模板见 `skills/redmine-digest/SKILL.md`）。
