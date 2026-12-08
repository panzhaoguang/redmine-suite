---
name: redmine-dev
description: |
  Redmine 个人工作流场景包（可选进阶，非必经）：我的待办看板、今日进展汇总、批量报工整理。Use when 用户要个人维度的成套汇总（今日进展看板/我的全部待办/本周我报了什么）。注意：「查我的任务」「改这个单子状态」「报 3 小时工」这类单条高频操作不走本技能，直接用顶层 rmx issue list --assigned me / issue transition / time log，速度更快。
version: "1.0.0"
parentSkill: redmine-suite
allowed-tools: Bash, Read
metadata:
  requires:
    bins: ["python3"]
---

# 开发者 · Redmine 子技能

这是 redmine-suite 的**可选场景包**（成套工作流才用；单条查/改/建直接用顶层 rmx 域命令，更快）。先读父技能的全局约定再执行。`RMX` = `python3 <套件路径>/scripts/rmx.py`（Windows 用 `py -3`）。

## SOP

### A. 我的看板

```bash
RMX report dev --md          # open 待办 / 今日到期 / 超期 / 近7天工时，一张表
```

### B. 报工（time log）

1. 先看活动类型：`RMX time activities`（无默认活动时 `activity_id` 必填）
2. `RMX time log --issue <id> --hours 1.5 --comment "联调接口" --dry-run`
3. 确认后 `--yes` 执行。**hours 是数字**（1.5），comments ≤255 字符

### C. 流转

```bash
RMX issue transition <id> --to "Resolved" --note "自测通过"
RMX issue update <id> --progress 60 --note "完成70%，剩余联调"
```

- `transition` 会先查工作流的 allowed_statuses，流转不合法会明确报错并列出可去状态
- 私密备注用 `--private-note`

## 输出模板

报工完成：

```
已报工 1.5h → #123（活动：开发，日期 2026-11-16）
今日累计 4h / 本周 18h
```

## 注意

- 「改状态」「报工」是写操作：先 dry-run 或向用户复述目标值再执行
- 批量关单（如清周会遗留）用 `RMX issue bulk-update --ids ... --status 5`，>5 条要 `--yes --confirm-batch`
