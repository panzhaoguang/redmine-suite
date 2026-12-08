---
name: redmine-pm-project
description: |
  Redmine 项目经理场景包（可选进阶，非必经）：项目健康度（超期/未指派/长期无更新）、WBS 任务树与进度卷积、跟进催办清单（issue followup）、成员负载、周会材料与项目周报。Use when 用户明确要成套项目管理视图（健康度/任务树/催办清单/周会材料/周报）。单条 issue 改状态/改指派不走本技能，直接用顶层 rmx issue update/transition；跨项目人力投入请用 redmine-dept-head。
version: "1.0.0"
parentSkill: redmine-suite
allowed-tools: Bash, Read
metadata:
  requires:
    bins: ["python3"]
---

# 项目经理 · Redmine 子技能

这是 redmine-suite 的**可选场景包**（成套工作流才用；单条查/改/建直接用顶层 rmx 域命令，更快）。先读父技能的全局约定再执行。`RMX` = `python3 <套件路径>/scripts/rmx.py`（Windows 用 `py -3`）。

## SOP

### A. 项目健康度速览（周会开场）

```bash
RMX report project --project <id> --md
RMX issue followup --project <id> --md          # 超期/无更新/子任务全完父未关/未指派
RMX project versions <id> --md
```

### B. 任务分解与跟进

```bash
RMX issue tree --project <id> --md              # WBS 树 + 进度
RMX issue subtask --parent <id> --subject "子任务" --yes
RMX issue bulk-update --ids 1,2,3 --assignee <uid> --yes --confirm-batch
```

- `issue tree` 同时给「Redmine done_ratio」和「按子任务加权进度」，两者不一致时向用户指出（Redmine 不自动卷积）
- `issue followup` 四类问题单：overdue / stale / unassigned / parent_all_children_closed

### C. 分派与流转

1. 改指派前先 `RMX project load <id> --md` 看谁负载轻
2. 单条流转 `RMX issue transition <id> --to "<状态名>" --note "..."`（先校验 allowed_statuses，工作流不允许会明确报错）
3. 批量改指派/优先级用 `bulk-update`（>5 条需 `--yes --confirm-batch`）

## 输出模板

项目健康度汇报：

```
## <项目名> 健康度
- open X / closed Y，平均进度 Z%
- 🔴 超期 N 条：#1、#2 …（负责人：…）
- 🟡 14 天无更新 M 条
- 🟢 未指派 K 条（建议今天分派）
- 版本 v1.0.0 到期 2026-12-15，预估/已用 …
```

## 注意

- 分派需要对该成员有可见性；Redmine 6.0 起用户可见性默认收紧，`meta.warnings` 有提示时必须转述
- 所有统计带上口径（open、时间窗、stale_days）
