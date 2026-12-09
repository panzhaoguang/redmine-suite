---
name: redmine-product
description: "需求池盘点、需求文档批量录入（父需求+子任务）、版本规划与验收催办。"
allowed-tools: Bash, Read
---

# 产品 · Redmine 场景包

`RMX` = redmine-suite 目录下的 `scripts/rmx`；单条建/查/改 issue 直接用顶层命令，不必读本文件。

**批量录入**（先给用户看计划全文）
1. 确认项目 id、tracker_id、版本 id、默认指派人
2. 计划文件：`## 标题` = 父需求（其后非列表行为 description）；`- 条目` = 子任务
3. `RMX issue import --file plan.md --project 1 --dry-run` → 确认后 `--yes --confirm-batch`
4. 中断用 `--resume` 续跑；`RMX issue tree --project 1 --md` 验证父子关系

**需求池盘点**
```bash
RMX report product --project 1 --md          # 跟踪器×状态矩阵
RMX issue list --project 1 --status open --sort priority:desc
```

**版本规划**：`RMX project versions 1 --md` → `RMX issue list --project 1 --fixed-version 3`。

注意：描述走 CommonMark；自定义字段 `--cf <id>=<值>`；批量建单永远先 `--dry-run`。
