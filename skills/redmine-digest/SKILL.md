---
name: redmine-digest
description: "定时简报执行器：日报、周报、超期预警，只读幂等。"
allowed-tools: Bash, Read
---

# 定时简报 · Redmine 场景包

只读、非交互、幂等；被定时任务调用时不得触发写操作或确认。

```bash
RMX digest daily --md          # 我的待办变化 / 今日到期 / 昨日报工
RMX digest weekly --md         # 本周关闭/新建、工时、口径
RMX digest overdue --md        # 按负责人分组的超期清单
RMX digest daily --md --force  # 忽略当日缓存
```

**定时任务**：用当前环境的定时任务能力（如 `doubao-cron-scheduler`）创建，prompt 模板：
“执行 Redmine 日报：`scripts/rmx digest daily --md`，stdout 原样整理输出，不询问、不追加查询、不改写操作；退出码非 0 时转述 `error.message` 与 `hint`。”
Cron 参考：日报 `0 0 9 * * *`、周报 `0 30 18 * * 5`、超期 `0 0 10 * * 1-5`。

防护：只读；输出只到 stdout；同日同类型命中缓存即复用；失败仍输出契约 JSON 并把提示转告用户。
