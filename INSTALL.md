# 安装与使用（Windows / Linux / macOS）

`redmine-suite` 的核心是零依赖独立程序 `scripts/rmx.py`（纯标准库，Python ≥3.9）。装到 skills 目录只是让 Agent 自动触发；**不装也能用**：拷到任意目录直接跑，配置与凭据在用户目录，换宿主不用重配。

## 1. 安装

```bash
bash install.sh                 # Linux / macOS（等价 python3 install.py）
powershell -ExecutionPolicy Bypass -File install.ps1    # Windows
```

安装器按 `--skills-dir` → `REDMINE_SKILLS_DIR`/`CODEBUDDY_SKILLS_DIR` → `~/.claude/skills` → `~/.codebuddy/skills` → `~/.workbuddy/skills` 顺序探测，自动备份旧版并原子替换，失败回滚。

```bash
python3 install.py --dry-run        # 只预览
python3 install.py --yes            # 非交互
python3 install.py --skills-dir DIR
python3 install.py --uninstall      # 删套件，保留 ~/.redmine-suite 用户数据
```

## 2. 首次配置（两步）

```bash
echo <API_KEY> | rmx config init --url https://<Redmine地址> --api-key-stdin
rmx start          # 自检 + 给出下一步（等价：doctor + prefs refresh）
```

Key 在 Redmine「我的账号」页右侧；程序自动剔除混入的控制字符（如 bash `read -s` 下 Ctrl+V 产生的 `0x16`，会导致 400 空响应体），并在 `key_sanitized` 回报。

**mTLS 站点**（报 `400 No required SSL certificate was sent` 才需要）：

```bash
rmx mtls user.p12 --yes          # p12 → PEM → 挂载 → 认证验证，一步完成
echo <密码> | rmx mtls user.p12 --pass-stdin --yes
rmx cert from-p12 user.p12       # 仅转换，分步用法
```

自动识别 Windows 导出的 RC2/3DES 老算法 p12 并回退 `-legacy`，无需手工 export。证书落在用户目录 `certs/client.pem`（0600），不进套件目录。

## 3. 日常

```bash
rmx issue list --assigned me --md          # 我的待办
rmx issue show 123 --md                    # 单条详情
rmx time log --issue 123 --hours 1.5 --comment "联调" --dry-run
rmx report project --project 1 --md
```

完整命令见 `references/cli-recipes.md`；Agent 触发规则见 `SKILL.md`。

## 4. 排障

| 现象 | 处置 |
|---|---|
| 401 / 403 | `rmx doctor`；401 重新 `config init`，403 属权限不足（自动降级） |
| 406 | 管理员在「管理 → 配置 → API」启用 REST web service |
| 证书/SAN/代理 MITM/mTLS | 见 `references/ca-and-tls.md` |
| 带 Key 仍 400 且响应体为空 | Key 混入控制字符，用 `--api-key-stdin` 重新写入 |

## 5. 数据位置

配置与凭据：Windows `%LOCALAPPDATA%\redmine-suite\`、macOS/Linux `~/.redmine-suite/`（密文绑定本机账号，拷走也解不开）。偏好（常用项目/别名/快捷指令）同目录 `prefs.json`。卸载套件不会删除这些。

## 6. 定时简报

对支持定时任务的 Agent 说“每天早上 9 点把 Redmine 简报发给我”，prompt 调 `rmx digest daily --md`；模板见 `skills/redmine-digest/SKILL.md`。
