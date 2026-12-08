---
name: redmine-suite
description: "Redmine 6.x 项目管理套件（统一 CLI rmx，独立程序，任何可执行命令的 Agent/终端均可用）。快速单查单改：项目（project list/show/update/members/versions/load）、问题（issue list/show/create/update/transition/subtask/tree）、耗时（time list/log/update/summary/activities）——任何单条操作直接执行，无需指定角色。凭据存系统保险箱（Windows DPAPI / macOS Keychain），支持自签 CA、双向 TLS（mTLS 客户端证书，p12 一键配置）与多 profile。另有可选的角色场景包（skills/ 子技能）：需求池与批量录入、项目健康度与跟进、跨项目人力投入、个人待办与报工、定时简报（digest，可定时）——仅在成套工作流场景参考，单条操作不走。Use when 用户提到 Redmine + 报工/工时/耗时/需求单/问题/排期/里程碑/版本/成员/负载/日报/周报/超期/催办/建单/流转/任务树，或任何 Redmine 读写操作。"
description_zh: "Redmine 6.x 项目管理套件，统一 CLI 完成项目、问题、耗时、成员、版本的查询与变更；凭据存系统保险箱，支持自签 CA 与 p12 客户端证书一键配置 mTLS 站点。"
description_en: "Redmine 6.x project management suite with a single CLI for projects, issues, time entries, members and versions; credentials in OS keychain, self-signed CA and one-command p12 client certificate setup for mTLS sites."
version: "1.5.0"
author: "panzh"
allowed-tools: Bash, Read
display_name: "redmine-suite"
metadata:
  requires:
    bins: ["python3"]
  cliHelp: "python3 scripts/rmx.py --help"
  alignedWith: "Redmine 6.x REST API（redmine.org wiki，2026-11 核实）"
---

# Redmine Suite

统一 CLI `scripts/rmx.py` 操作 Redmine 6.x REST API。**零第三方依赖**（纯 Python 标准库），凭据走系统保险箱，支持自签 CA。

## 0. 意图直达（先读这里：单查单改不需要任何角色）

**用户不会、也不需要指定角色**——一个人常有多种角色，随用随取。绝大多数请求是「查一下 / 改一下 / 记一条」，按下面速查表**直接执行**，不要路由到子技能：

| 用户想要 | 直接执行 |
|---|---|
| 看项目 | `rmx project list --md` / `rmx project show <id或identifier> --md` |
| 改项目 | `rmx project update <id> --name 新名 --yes`（需管理权限） |
| 查问题 | `rmx issue list --project <p> --status open --md` / `rmx issue show <id> --md` |
| 改问题 | `rmx issue update <id> --status 进行中 --note 备注 --yes` |
| 改状态 | `rmx issue transition <id> --to 已解决 --yes`（自动校验工作流） |
| 建问题/子任务 | `rmx issue create ...` / `rmx issue subtask --parent <id> --subject ...` |
| 记耗时 | `rmx time log --issue <id> --hours 3.5 --comment 说明 --yes` |
| **改耗时** | `rmx time update <耗时id> --hours 6 --comment 修正 --yes` |
| 查耗时 | `rmx time list --issue <id> --md` / 汇总 `rmx time summary --from ... --by user` |
| 看成员/版本 | `rmx project members <id>` / `rmx project versions <id>` |
| 我自己 | `rmx me` / `rmx issue list --assigned me` |
| **耗时日报（总结/点名）** | `py -3 scripts/daily_report.py --date YYYY-MM-DD`（默认今天）；一步输出完整 Markdown：总览 + 工作性质分布 + 项目/产品线明细（含人员工作）+ 登记待改进点名。产品线各成一行、子项目并入所属线，全部按工时降序 |
| **耗时周报** | `py -3 scripts/weekly_report.py --week-of YYYY-MM-DD`（默认刚结束的完整周）；在日报基础上增加每日分布 + 人员工时排行，其余规则一致 |

写操作统一走 **dry-run 预览 → 确认（--yes）→ 审计** 三态门禁；先给用户看预览再执行。

**动手前先 `prefs show`**：用户保存过常用项目、别名、快捷指令就直接用，不要重复问。
`--project` 支持别名（如 `--project DR平台`），不必先查 id。

## 0.1 进阶场景包（可选，仅成套工作流才参考）

只有当请求是**成套工作流**（而非单条操作）时才读对应子技能——把角色当工具箱里的专用模板，随取随用，可同时用多个：

| 场景信号（措辞示例） | 参考 |
|---|---|
| 「把需求文档分解录入」「需求池盘点」「版本规划」 | `skills/redmine-product/` |
| 「项目健康度」「WBS 任务树」「跟进催办清单」「周会材料」 | `skills/redmine-project/` |
| 「跨项目对比」「部门人力投入」「人均工时」 | `skills/redmine-dept/` |
| 「每天自动发简报」「定时超期提醒」 | `skills/redmine-digest/`（配合 automation-task-manager） |
| 单条查/改/建/报工 | **不走子技能**，用第 0 节速查表 |

**词义消歧**：
- 「工时/耗时」→ `time` 域；「排期/里程碑」→ `project versions` / `issue --due`
- 「我的任务」→ `issue list --assigned me`（不用先认定用户是开发者）
- 「需求」单条 → `issue` 域；成批录入/需求池 → `redmine-product`

## 1. 首次使用与配置变更

`rmx.py` 是**独立程序**，不依赖特定宿主：任何能执行命令的 Agent 都按下面协议接入。

**初始配置（两步）**：

1. 探测：`rmx setup`——已配置返回 `already_configured`；未配置且非 TTY 返回 `needs_config` + steps。
2. 写入（Agent 驱动，Key 走管道，不进命令行/聊天）：
   ```bash
   echo <API_KEY> | python3 scripts/rmx.py config init --url https://<地址> --api-key-stdin
   ```
3. 验证：`rmx doctor` 无 fail → `rmx prefs refresh` 缓存项目列表 → 可选 `rmx prefs set --default-project <id>`。

**mTLS 站点（强制客户端证书，本类 p12 证书）**：多一条命令即可，不用手工转 PEM、不用判断算法：
```bash
rmx mtls <user.p12> --yes        # p12 → PEM → 挂载到 profile → 认证验证，一步完成
rmx mtls <user.p12> --dry-run    # 写操作前预览
```
- 自动识别 Windows 导出的 RC2/3DES 老算法 p12 并回退 `-legacy`，自动补 `OPENSSL_MODULES`；无需 `--legacy` 参数或手工 export。
- PEM 落在用户数据目录 `certs/client.pem`（0600，证书+私钥同文件），**不进 skill 目录/审计/聊天**。
- 有密码的 p12：`echo <密码> | rmx mtls <user.p12> --pass-stdin --yes`。
- 仅这一类型站点需要；普通单向 TLS 站点跳过本步。分步做法与排障见 `references/ca-and-tls.md`。

**Key 输入注意**：`config init` / `config update --api-key-stdin` / 交互 `getpass` 会自动剔除混入的控制字符（如 bash `read -s` 下按 Ctrl+V 产生的 `0x16`），并在输出里用 `key_sanitized` 报告清除了几个；不会静默改写。清洗后不是 40 位 hex 会给 `key_format_warning`。

**配置变更（后续随时）**：`rmx config update`——交互终端逐项问答（回车保持不变）；非交互用参数：
```bash
rmx config update --url https://新地址
rmx config update --ca-bundle /path/ca.pem
echo <新KEY> | rmx config update --api-key-stdin
```

**排障**：证书链/SAN/代理 MITM/**mTLS** 看 `references/ca-and-tls.md`；
`400 No required SSL certificate was sent` = 需要客户端证书；
**带 Key 却返回 400 且响应体为空** = 多半是 Key 混入控制字符（见上），或网关自定义校验，用不带 Key 的请求对照可区分。

## 1.1 个人偏好（prefs，用户级数据，不属于 skill）

常用信息存 `~/.redmine-suite/prefs.json`（Windows `%LOCALAPPDATA%` 或 `%USERPROFILE%\.redmine-suite\`），**不在套件目录内**，随用户走、不随套件分发：

| 内容 | 命令 | 用途 |
|---|---|---|
| 常用项目 | `prefs set --default-project 1` | AI 每次 `prefs show` 读取，查询自动带项目 |
| 项目别名 | `prefs alias add DR平台 1` | `--project DR平台` 直接可用（非数字值自动解析） |
| 常用操作 | `prefs shortcut add 今日待办 "issue list --assigned me --status open"` | `rmx run 今日待办 [附加参数]` 一键执行 |
| 项目缓存 | `prefs refresh` | 拉取项目列表缓存 id/名称/identifier |
| 其他默认值 | `prefs set --time-activity 9` / `--set k=v` | 报工默认活动等 |

- **开始会话先 `rmx prefs show`**：有 default_project / 别名 / 快捷指令就用，减少重复询问
- 缓存超 7 天（`stale_days`）提示用户 `prefs refresh`；项目成员变动后也应刷新
- `prefs clear` 清空（写操作，需确认）

## 2. 全局约定（所有子技能共用）

- **调用方式**：`python3 <套件路径>/scripts/rmx.py <命令>`（Windows: `py -3`）。`rmx.py` 与 `scripts/lib/` 拷到任意目录都能独立运行（凭据/配置在用户目录，不在套件内）
- **全局参数**（可出现在命令任意位置）：
  - `--md` 输出人读 Markdown 表格；默认输出 JSON
  - `--profile <name>` 多实例（生产/测试）
  - `--dry-run` 写操作只预览 payload
  - `--yes` 跳过确认（**非交互环境执行写操作必须**，否则退出码 10）
  - `--confirm-batch` 批量 >5 条时与 `--yes` 同用
  - `--as <login>` 管理员代查（非管理员会被服务端静默忽略，CLI 会警告）
- **输出契约**（JSON 模式）：
  ```json
  {"ok": true, "data": [...], "meta": {"total": N, "warnings": [...]}}
  {"ok": false, "error": {"code": "...", "message": "...", "hint": "...", "errors": [...]}}
  ```
- **退出码**：0 成功 / 2 参数错 / 3 认证 / 4 网络或 TLS / 5 权限不足无降级 / 6 服务端 422 校验错（`errors` 数组透传）/ 10 需确认
- **AI 判断规则**：只信 `ok` 字段和退出码，不要从自然语言输出里猜；`meta.warnings` 里是降级/口径提示，**必须向用户转述**

## 3. 安全红线（不可协商）

1. API Key 只从 stdin 或环境变量进入，**永不进命令行参数、永不写进文档/日志/聊天**
2. 写操作三态：`--dry-run` 预览 → 确认（TTY 问 yes / 非交互 `--yes`）→ 执行；全程记审计
3. 删除类操作（删 issue/工时/版本）没有裸命令，只能 `raw --method DELETE`
4. `verify_tls=false` 视为异常状态，doctor 会标 fail
5. 展示统计数字时必须带上口径（open/closed/时间窗），`meta.warnings` 里的权限降级要说明

## 4. 命令速查

```bash
# 查看
python3 scripts/rmx.py me
python3 scripts/rmx.py project list --md
python3 scripts/rmx.py issue list --project 1 --status open --assigned me
python3 scripts/rmx.py issue show 123 --include journals,children
python3 scripts/rmx.py time list --project 1 --from 2026-11-01 --to 2026-11-30
python3 scripts/rmx.py time summary --project 1 --by user
python3 scripts/rmx.py project versions 1

# 写（先 dry-run）
python3 scripts/rmx.py issue create --project 1 --subject "标题" --dry-run
python3 scripts/rmx.py issue import --file plan.md --project 1 --dry-run
python3 scripts/rmx.py issue transition 123 --to "Resolved" --note "已完成"
python3 scripts/rmx.py issue update 123 --status "进行中" --note "备注" --dry-run
python3 scripts/rmx.py time log --issue 123 --hours 3.5 --comment "说明" --dry-run
python3 scripts/rmx.py time update 2 --hours 6 --comment "修正" --dry-run   # 改单条耗时
python3 scripts/rmx.py project update 1 --name "新名" --dry-run              # 改项目（需管理权限）

# 分析
python3 scripts/rmx.py issue tree --project 1 --md
python3 scripts/rmx.py issue followup --project 1 --md
python3 scripts/rmx.py project load 1 --md
python3 scripts/rmx.py report project --project 1 --md
python3 scripts/rmx.py digest weekly --md

# 个人偏好
python3 scripts/rmx.py prefs show
python3 scripts/rmx.py prefs refresh
python3 scripts/rmx.py run 今日待办            # 执行保存的快捷指令

# 首次配置（mTLS 站点）
python3 scripts/rmx.py setup
python3 scripts/rmx.py mtls <user.p12> --yes

# 排障
python3 scripts/rmx.py doctor
python3 scripts/rmx.py raw --method GET --path /issues.json --param project_id=1
```

完整命令/参数/API 对照：`references/api-endpoints.md`、`references/cli-recipes.md`；TLS/mTLS 排障见 `references/ca-and-tls.md`。
6.x 语法兼容（分页、耗时分数、用户接口降级）由 `scripts/lib/client.py` 内置处理，写解析/统计逻辑前先读该文件。
