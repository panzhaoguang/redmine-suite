# 日报 / 周报 / 预警模板与数据口径

> 按需加载：仅在生成日报/周报/预警时读取，日常单条操作不需要。
> 所有统计数字必须带口径。`meta.warnings` 里的降级提示要转述给用户。

## 日报（digest daily）

数据窗口：昨日全天 + 当前 open 快照。

```markdown
# Redmine 日报 2026-11-16

## 我的状态
- open 待办 38 条；今日到期 2 条
- 昨日报工 **7.5h**（4 条）
- 昨日有动态 6 条

## 今日到期 / 超期
- #101 [In Progress] 申报数据校验规则（超期）
- #102 [New] 回执展示
```

口径：`updated_on>=昨日00:00Z`；到期/超期 = `due_date<=today` 且 `status_id=open`。

## 周报（digest weekly）

```markdown
# Redmine 周报 2026-11-10 ~ 2026-11-16

- 本周关闭 5 条，新建 3 条，报工 **32h**

## 本周关闭
- #101 …
```

口径：`closed_on` 过滤器在部分版本不可用（官方 wiki 未列）；不支持时 CLI 在输出中注明，可回退解析 journals 的状态变更记录。

## 超期预警（digest overdue）

```markdown
# 超期预警 2026-11-16

- 超期 open 共 12 条

### 张三（5 条）
- #101 申报校验规则 — 超期 7 天
```

口径：`due_date < today` 且 open，按负责人分组（未指派单归"未指派"），带超期天数。

## 项目健康度（report project）

```markdown
## 项目健康度（vpp-dr）
- open 150 / closed 100，平均进度 40%
- 🔴 超期 3（#5、#11、#20）
- 🟡 14 天无更新 12
- 🟢 未指派 49

### 开放版本
- v1.0.0 | 到期 2026-12-15 | 预估 120 / 已用 45
```

## 部门汇总（report dept）

```markdown
## 部门跨项目汇总（3 个项目）

| 项目 | open | closed | 超期 | 未指派 | 无更新 | 平均进度 |
|---|---|---|---|---|---|---|
| vpp-dr | 150 | 100 | 3 | 49 | 12 | 40% |
| **合计** | **320** | | | | | |
```

## 成员负载（project load）

```markdown
## 成员负载（项目 1）

| 成员 | 类型 | 角色 | 待办(open) | 工时(h) |
|---|---|---|---|---|
| 成员1号 | user | Manager,Developer | 25 | 2.25 |
```

口径：open issue 指派数 + 区间工时（仅可见数据，权限受限时 warnings 说明）。

## 任务树（issue tree）

```markdown
## 任务树
- #100 [In Progress] 现货申报 — 张三 | 进度 30%(按子任务加权 65%) | 到期 2026-12-01
  - #101 [Closed] 校验规则 — 李四
  - #102 [New] 回执展示 — 王五
```

`done_ratio` 与加权进度不一致时两个都给，由人判断（Redmine 不自动卷积）。

## 幂等与定时

- 同日同类型缓存于 `<home>/cache/digest-<type>-<date>.md`，重跑直接复用；`--force` 覆盖
- 定时任务 prompt 模板与 Cron 见 `skills/redmine-digest/SKILL.md`
