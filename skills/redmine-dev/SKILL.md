---
name: redmine-dev
description: "个人待办看板、今日进展汇总、报工整理与批量关单。"
allowed-tools: Bash, Read
---

# 个人工作流 · Redmine 场景包

`RMX` = redmine-suite 目录下的 `scripts/rmx`；单条报工/改状态直接用顶层命令。

**我的看板**：`RMX report dev --md`（open 待办 / 今日到期 / 超期 / 近 7 天工时，一张表）

**报工**
1. `RMX time activities` 查 activity_id（无默认活动时必填）
2. `RMX time log --issue 123 --hours 1.5 --comment "联调" --dry-run` → `--yes`
3. `hours` 是数字；`comments` ≤255 字符

**流转与批量**
```bash
RMX issue transition 123 --to "Resolved" --note "自测通过"   # 自动校验 allowed_statuses
RMX issue update 123 --progress 60 --note "剩余联调"
RMX issue bulk-update --ids 101,102,103 --status 5 --yes --confirm-batch
```

写操作先 dry-run 或向用户复述目标值；私密备注用 `--private-note`。
