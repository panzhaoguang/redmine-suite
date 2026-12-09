---
name: redmine-suite
description: "Redmine 6.x 项目管理 CLI：查改项目、问题(issue)、工时/耗时/报工、成员、版本/里程碑/排期，支持需求单建单与批量录入、任务树、健康度、负载、超期催办、流转、日报周报。用于任何 Redmine 读写与统计。"
allowed-tools: Bash, Read
metadata:
  version: "1.6.1"
  author: "panzh"
  requires:
    bins: ["python3"]
  cliHelp: "scripts/rmx --help"
---

# Redmine Suite

统一 CLI 操作 Redmine 6.x REST API，纯标准库零依赖。下文 `RMX` = 本技能目录下的 `scripts/rmx`（Windows `scripts/rmx.cmd`；兜底 `python3 scripts/rmx.py`）。执行过一次 `RMX install --yes` 后可直接写 `rmx ...`。

## 0. 意图直达（单查单改直接执行，不要路由子技能）

| 用户想要 | 直接执行 |
|---|---|
| 看/改项目 | `RMX project list --md` · `RMX project show 1 --md` · `RMX project update 1 --name 新名 --yes` |
| 查问题 | `RMX issue list --project 1 --status open --md` · `RMX issue show 123 --md` |
| 改问题/改状态 | `RMX issue update 123 --status 进行中 --note 备注 --yes` · `RMX issue transition 123 --to 已解决 --yes` |
| 建问题/子任务 | `RMX issue create --project 1 --subject 标题 --yes` · `RMX issue subtask --parent 123 --subject 子任务 --yes` |
| 记/查耗时 | `RMX time log --issue 123 --hours 3.5 --comment 说明 --yes` · `RMX time list --issue 123 --md` · `RMX time update <耗时id> --hours 6 --yes` |
| 我的待办 | `RMX me` · `RMX issue list --assigned me --md` |
| 汇总/报表 | `RMX time summary --project 1 --by user --md` · `RMX report project --project 1 --md` · `RMX project load 1 --md` |
| 日报/周报 | `python3 scripts/daily_report.py [--date YYYY-MM-DD]` · `python3 scripts/weekly_report.py [--week-of YYYY-MM-DD]` |

写操作三态：`--dry-run` 预览 → 确认（TTY 输 yes / 非交互加 `--yes`）→ 审计。批量 >5 条另需 `--confirm-batch`。

项目别名在解析 `--project` 时自动生效（如 `--project DR平台`），不必预先查询；只有用户提到“常用项目/别名/快捷指令”或要设置默认值时才跑 `RMX prefs show`，已有的别名和快捷指令（`RMX run 今日待办`）直接用，别再问。

## 1. 配置（首次 / 变更）

1. `RMX setup` 探测：已配置回 `already_configured`，否则回引导步骤。
2. 写入（Key 走管道，永不进命令行）：`echo <KEY> | RMX config init --url https://<地址> --api-key-stdin`
3. 一键自检：`RMX start`（配置+连通+偏好，并给出下一步）；细节排错用 `RMX doctor`
4. 可选短命令：`RMX install --yes` 把 `rmx` 装进用户目录（不改 PATH，不在 PATH 时会提示怎么加）
5. 换地址/Key/CA：`RMX config update [--url ... | --ca-bundle ...]`；Key 同走 `--api-key-stdin`
6. mTLS（报 `400 No required SSL certificate was sent` 才需要）：`RMX mtls <user.p12> --yes` 一步完成转换+挂载+验证；有密码加 `--pass-stdin`

排障与证书细节见 `references/ca-and-tls.md`；Key 混入控制字符（带 Key 返回 400 空响应体）由 CLI 自动清洗并在 `key_sanitized` 回报。

## 2. 输出与判读

- 默认 JSON `{"ok":true,"data":...,"meta":{}}`；错误 `{"ok":false,"error":{"code","message","hint","errors"}}` 走 stderr
- `--md` 人读表格（**默认优先用**）；`--compact` 紧凑 JSON；`--fields id,subject,status` 只留指定字段（作用于列表摘要字段，`--full` 取原始对象）；`--brief` 详情摘要 + 最近 3 条评论；`--quiet` 省略 meta 计数（`warnings` 始终保留）；`issue show` 的描述默认截断到 500 字，`--full` 看完整
- 退出码：0 成功 / 2 参数 / 3 认证 / 4 网络或 TLS / 5 权限 / 6 校验 422 / 10 需确认
- **只信 `ok` 与退出码**，不要从文字里猜；`meta.warnings` 的降级与口径提示必须转述；统计必须带口径（open/closed/时间窗）

## 3. 安全红线

1. API Key 只从 stdin 或环境变量进入，永不进参数、文档、日志、聊天
2. 写操作必须走 dry-run → 确认 → 审计，不绕过
3. 删除只能 `RMX raw --method DELETE --path ...`（同样过门禁）
4. `verify_tls=false` 视为异常，doctor 标 fail
5. 展示数字必须带口径，权限降级必须说明

## 4. 参考（按需加载，不要预读）

- 完整参数：`references/cli-recipes.md`；API 端点/6.x 差异：`references/api-endpoints.md`
- 证书/mTLS 排障：`references/ca-and-tls.md`；凭据存放：`references/credential-security.md`；日报周报模板：`references/report-templates.md`
- `scripts/lib/client.py` 已内置分页、耗时分数兼容、权限降级，写解析前先读它

## 5. 子技能（仅成套工作流才读，单条查/改/建/报工不走）

需求池/批量录入/版本规划 → `skills/redmine-product/`；健康度/WBS/催办/周会 → `skills/redmine-project/`；跨项目/部门人力 → `skills/redmine-dept/`；个人待办与报工 → `skills/redmine-dev/`；定时简报 → `skills/redmine-digest/`。
词义：工时→`time`；排期→`project versions`/`issue --due`；需求单条→`issue`，成批→`redmine-product`。

