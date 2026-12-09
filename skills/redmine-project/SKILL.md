---
name: redmine-project
description: "项目健康度、WBS 任务树、跟进催办清单、成员负载与周会材料。"
allowed-tools: Bash, Read
---

# 项目经理 · Redmine 场景包

`RMX` = redmine-suite 目录下的 `scripts/rmx`；单条 issue 改状态/改指派直接用顶层命令。

**健康度速览（周会开场）**
```bash
RMX report project --project 1 --md
RMX issue followup --project 1 --md      # 超期/无更新/未指派/子任务全完父未关
RMX project versions 1 --md
```

**任务分解与跟进**
```bash
RMX issue tree --project 1 --md          # done_ratio 与按子任务加权进度并列，不一致要向用户指出
RMX issue subtask --parent 100 --subject "校验规则" --yes
RMX issue bulk-update --ids 1,2,3 --assignee 10 --yes --confirm-batch
```

**分派**：先 `RMX project load 1 --md` 看负载，再改指派。

输出格式：open/closed 与平均进度、🔴 超期清单、🟡 14 天无更新、🟢 未指派、版本到期。统计带口径（open/时间窗/stale_days），`meta.warnings` 必须转述。
