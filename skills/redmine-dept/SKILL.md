---
name: redmine-dept-head
description: |
  Redmine 部门负责人场景包（可选进阶，非必经）：跨项目汇总（多项目健康度对比）、部门人力投入与人均工时（time summary by user）、成员负载横向对比、团队异常预警、管理员代查成员视图（--as）。Use when 用户问的是跨项目/部门级/人力投入/风险面这类成套汇总。单项目单条操作不走本技能，直接用顶层 rmx 域命令。
version: "1.0.0"
parentSkill: redmine-suite
allowed-tools: Bash, Read
metadata:
  requires:
    bins: ["python3"]
---

# 部门负责人 · Redmine 子技能

这是 redmine-suite 的**可选场景包**（成套工作流才用；单条查/改/建直接用顶层 rmx 域命令，更快）。先读父技能的全局约定再执行。`RMX` = `python3 <套件路径>/scripts/rmx.py`（Windows 用 `py -3`）。

## SOP

### A. 跨项目汇总

```bash
RMX project list --md                     # 先确认项目清单
RMX report dept --projects 1,2,3 --md     # 各项目健康度对比 + 合计
```

### B. 人力投入分析

```bash
RMX project load <id> --md                       # 单项目成员负载
RMX time summary --project <id> --by user --md   # 区间工时分布
RMX time summary --by project --md               # 项目投入分布（不限项目时按条目自带项目分组）
```

- 普通账号可能看不到他人工时：结果为空或 `meta.warnings` 有权限提示时，明确告知"权限受限"，**不要输出 0 误导**
- 管理员账号可 `--as <login>` 代查某成员的视图（非管理员会被服务端静默忽略，CLI 会警告）

## 输出模板

```
## 部门周视图
| 项目 | open | 超期 | 无更新 | 平均进度 |
|---|---|---|---|---|
| VPP DR 平台 | 150 | 3 | 12 | 40% |
风险面：项目 X 超期集中（负责人：…）；成员 Y 待办 25 条明显过载，建议重新分派。
```

## 注意

- `/users.json`、`/roles.json`、`/groups.json` 需要管理员；普通账号走 memberships 降级，成员可能不全（Redmine 6.0 默认收紧用户可见性）
- 跨项目统计量大，一次 `--projects` 别超过 10 个项目
