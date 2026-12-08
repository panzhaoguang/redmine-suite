---
name: redmine-pm-product
description: |
  Redmine 产品经理场景包（可选进阶，非必经）：需求池盘点、把需求文档分解为「父需求 + 子任务」批量录入（issue import）、版本/里程碑规划与进度（versions）、需求评审与验收催办。Use when 用户明确要成套需求工作流（需求池盘点/批量录入/版本规划/验收催办）。单条 issue 查/改/建不走本技能，直接用顶层 rmx issue 域命令；报工/改状态同理。
version: "1.0.0"
parentSkill: redmine-suite
allowed-tools: Bash, Read
metadata:
  requires:
    bins: ["python3"]
---

# 产品经理 · Redmine 子技能

这是 redmine-suite 的**可选场景包**（成套工作流才用；单条查/改/建直接用顶层 rmx 域命令，更快）。先读父技能的全局约定（输出契约/全局参数/安全红线）再执行命令。命令统一用 `RMX` 代指 `python3 <套件路径>/scripts/rmx.py`（Windows 用 `py -3`）。

## SOP

### A. 把需求文档录入 Redmine（最常用）

1. 让用户确认：目标项目 id、跟踪器（需求/Feature 的 tracker_id，用 `RMX meta` 类查询或问用户）、版本 id、默认指派人
2. 生成计划文件（Markdown 格式，**先给用户看全文**）：
   ```markdown
   ## 现货申报模块
   支持售电公司、大用户、负荷侧VPP的现货日前申报。
   - 申报数据校验规则
   - 申报结果回执展示
   ```
   规则：`## 标题` = 父需求（其后非列表行进 description）；`- 条目` = 子任务（自动挂 parent_issue_id）
3. `RMX issue import --file plan.md --project <id> --dry-run` 预览
4. 用户确认后去掉 `--dry-run` 加 `--yes --confirm-batch` 执行
5. 中断/失败后用 `--resume` 续跑（state 文件记录已建 id，不重复建单）
6. `RMX issue tree --project <id> --md` 验证父子结构

### B. 需求池盘点

1. `RMX report product --project <id> --md` 出跟踪器×状态矩阵
2. `RMX issue list --project <id> --status open --sort priority:desc` 看积压明细
3. 输出模板：矩阵表 + Top 待办 + 卡点清单（长期停在 New 的单子）

### C. 版本/里程碑规划

1. `RMX project versions <id> --md` 看版本与到期
2. `RMX issue list --project <id> --status open` + 按 `fixed_version` 分组给用户
3. 需求拆解进版本：建单时 `--version <id>`

## 输出模板

需求录入完成后向用户汇报：

```
已导入 N 条（父需求 x + 子任务 y）：
- #<id> <标题>（z 个子任务）
状态文件：<path>（中断可 --resume 续跑）
验证：issue tree 已确认父子关系正确
```

## 注意

- 需求描述进 `description`（支持 CommonMark；Redmine 6 已弃用旧 Markdown 方言）
- 自定义字段用 `--cf <字段id>=<值>`；字段 id 先 `RMX issue show <样例单> --include ""` 看现有值
- 批量建单永远先 `--dry-run`，父需求要先建（CLI 自动处理顺序与续跑）
