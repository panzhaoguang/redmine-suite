---
name: redmine-digest
description: |
  Redmine 定时简报执行器：被自动化调度以非交互方式调用（digest daily/weekly/overdue），输出纯 Markdown 到 stdout 供消息推送，全程只读、无需确认、幂等（同日同类型只生成一次，--force 覆盖）。Use when 环境变量 CODEBUDDY_SESSION_TYPE=automation，或用户要设置「每天/每周自动发 Redmine 简报」的定时任务（用 automation-task-manager 创建任务，prompt 里调本命令）。即时手看数据不走本技能，直接用顶层 rmx report/digest --force。
version: "1.0.0"
parentSkill: redmine-suite
allowed-tools: Bash, Read
metadata:
  requires:
    bins: ["python3"]
---

# 定时简报 · Redmine 子技能

这是 redmine-suite 的子技能。本技能**只读、非交互、幂等**——被 automation 会话调用时不得触发任何写操作或交互确认。

## 命令

```bash
RMX digest daily --md      # 日报：我的待办变化 / 今日到期 / 昨日报工
RMX digest weekly --md     # 周报：本周关闭/新建、工时、口径提示
RMX digest overdue --md    # 超期预警：按负责人分组的超期清单
RMX digest daily --md --force   # 忽略当日缓存重新生成
```

`RMX` = `python3 <套件路径>/scripts/rmx.py`（Windows 用 `py -3`）。

## automation 对接

创建定时任务用 automation-task-manager（存在 `automation_update` MCP 时优先用 MCP）。推荐 prompt 模板：

```
执行 Redmine 日报简报。直接运行：
py -3 ~/.codebuddy/skills/redmine-suite/scripts/rmx.py digest daily --md
把 stdout 原样整理后输出，不要询问确认，不要额外查询，不要改成写操作。
若退出码非 0，把 error.message 与 hint 转告用户。
```

Cron 参考（6 位：秒 分 时 日 月 周）：日报 `0 0 9 * * *`、周报 `0 30 18 * * 5`、超期预警 `0 0 10 * * 1-5`。

## 防护规则（写死）

1. digest 永远只读；**不要**在 automation 会话里执行任何 `issue create/update/transition`、`time log` 等写命令
2. 输出只到 stdout，不追问、不确认
3. 幂等：同日同类型命中缓存直接复用；需要重算才加 `--force`
4. 失败时输出仍是合法契约 JSON（`{"ok":false,...}`），把 `error.message` + `hint` 转告用户，不要静默吞掉

## 数据口径

- 日报 = 昨日全天更新 + 当前 open 快照 + 今日到期（`due_date<=today` 且 open，含超期标注）+ 昨日工时
- 周报 = 本周一至今的关闭/新建 + 报工合计。`closed_on` 过滤器在部分版本不可用（官方 wiki 未列），不支持时输出里会注明口径来源
- 超期 = `due_date < today` 且 open，按负责人分组、带超期天数
- 所有统计以运行 API Key 的身份为准（automation 场景即配置者本人）
