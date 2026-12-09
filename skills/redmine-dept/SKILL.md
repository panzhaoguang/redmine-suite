---
name: redmine-dept
description: "跨项目对比、部门人力投入、人均工时与风险面汇总。"
allowed-tools: Bash, Read
---

# 部门负责人 · Redmine 场景包

`RMX` = redmine-suite 目录下的 `scripts/rmx`；单项目单条操作直接用顶层命令。

**跨项目汇总**
```bash
RMX report dept --projects 1,2,3 --md      # 健康度对比 + 合计（一次 ≤10 个项目）
```

**人力投入**
```bash
RMX project load 1 --md                          # 成员负载
RMX time summary --project 1 --by user --md      # 区间工时分布
RMX time summary --by project --md               # 项目投入分布
```

普通账号可能看不到他人工时：结果为空或 `meta.warnings` 有权限提示时明确说“权限受限”，**不要输出 0 误导**。管理员可 `--as <login>` 代查（非管理员被服务端忽略，CLI 会警告）。

输出：项目×open×超期×无更新×平均进度表 + 风险面（超期集中项目、待办过载成员）。
