# 企业实例规则（必填项与流转约束）

> 按需加载：**第一次在本实例上建单/报工/改状态前读一遍**。规则是各家自己配的，换实例就会变。

Redmine 的「必填」来自三处：自定义字段的 `is_required`、工作流配置、以及插件或服务端脚本。这些都不在 REST 响应里说明，**只有提交失败才知道**（422，缺哪个字段还不一定说清）。所以 `rmx` 把它们记在本地 `rules.json` 里，发请求前先判一次。

## 本实例已知约束（2026-12 核实）

| 动作 | 必填 | 说明 |
|---|---|---|
| 提交工时 `time log` | **issue + 活动 + 备注** | 缺任一被服务端拒；本地先拦。备注可以各不相同（不同事各记一条） |
| 单日工时合计 > 12h | 只提醒 | `meta.warnings` 提示，不阻断 |
| 改为「已排期」 | **指派人 + 开始日期 + 结束日期** | `assigned_to_id` / `start_date` / `due_date` |
| 改为「已解决」 | **评分 + 审核人** | 自定义字段 30（A/B/C）、自定义字段 25（用户） |
| 建任何问题 | **来源** | 自定义字段 2，`is_required=true`，取值 17=内部 / 16=外部 |

字段 id 对照（`GET /custom_fields.json` 可复核）：

| id | 名称 | 类型 | 适用跟踪器 |
|---|---|---|---|
| 2 | 来源 | 枚举（内部/外部） | 全部，必填 |
| 25 | 审核人 | 用户 | 任务/缺陷/需求/故障等 |
| 30 | 评分 | 列表 A/B/C | 任务/缺陷/需求/故障等 |
| 41 | 参与人员 | 用户 | 同上（非必填） |
| 50/51 | 原因分析 / 解决方案 | 文本 | 缺陷、故障（非必填） |

## 按规则写命令

```bash
# 报工：issue 与备注都不能少
RMX time log --issue 10772 --hours 2 --activity 开发 --comment "联调接口" --yes

# 排期：状态 + 指派人 + 起止日期一次给全
RMX issue transition 10772 --to 已排期 \
    --assignee me --start-date 2026-12-10 --due-date 2026-12-20 --yes

# 解决：评分走 --cf 30=<A|B|C>，审核人走 --cf 25=<用户id>
RMX issue transition 10772 --to 已解决 --cf 30=A --cf 25=77 --yes

# 建单记得带来源
RMX issue create --project 160 --tracker 任务 --subject "标题" --cf 2=17 --yes
```

缺字段时不会发请求，直接报：

```json
{"ok": false, "error": {
  "code": "RULE_VIOLATION",
  "message": "改为「已排期」还缺：指派人、开始日期、结束日期",
  "hint": "随流转一起给：--assignee / --start-date / --due-date / --cf <字段id>=<值>；规则来自 …/rules.json"
}}
```

退出码 `6`（校验失败），与 422 同一档——脚本不必区分「本地拦的还是服务端拒的」，都按「补齐重试」处理。

## 怎么改

规则文件是普通 JSON，**保存即生效**，不用重启：

```bash
RMX rules path                 # 打印路径，默认 ~/.redmine-suite/rules.json
RMX rules show --md            # 看当前生效的规则
RMX rules init --force         # 重写为默认（会覆盖，先备份）
```

结构：

```json
{
  "version": 1,
  "time_log": {"require": ["issue", "comment"]},
  "transitions": {
    "已排期": {"require": ["assigned_to", "start_date", "due_date"]},
    "已解决": {"require": ["custom_field:30", "custom_field:25"]}
  },
  "labels": {"custom_field:30": "评分（自定义字段 30）"}
}
```

- `require` 里可写：`issue`、`comment`、`hours`、`assigned_to`、`start_date`、`due_date`、`custom_field:<id>`
- `transitions` 的键是**状态名称**（与 `rmx meta statuses` 一致），值是该状态的必填项
- `labels` 只影响报错文案，可随意改
- **删除 `rules.json` 即关闭本地预校验**（回到「发出去让服务端拒」的老行为），适合脚本化、或规则频繁变动的实例

## 换到别的 Redmine 怎么摸清规则

1. `RMX raw --path /custom_fields.json` → 找 `customized_type=issue` 且 `is_required=true` 的字段，记 id
2. `RMX issue show <id> --full` → 看 `custom_fields` 与 `allowed_statuses`，知道哪些字段存在、能去哪些状态
3. 直接试一次 `--dry-run`；dry-run 只展示 payload，不触发校验，所以**规则要靠 rules.json 自己写**（这正是本文档存在的原因）
4. 拿不准就先在测试项目上真提一次，读错误信息，再回填 `rules.json`

## 注意

- 规则是**本地镜像**，与服务端配置可能漂移；服务端一旦放开必填，本地仍会拦——改 `rules.json` 即可
- 本 skill 不猜字段含义：`--cf 30=A` 里的 `A` 就是服务端 `possible_values` 的 value，别写成「优」
- 流转能否到达某状态由服务端工作流决定，本地只校验「到了之后必填项有没有」。工作流不允许时仍是 `TRANSITION_NOT_ALLOWED`

## 状态、类型与工作流

| 数据 | 能否从 REST 拿 | 本地位置 | 命令 |
|---|---|---|---|
| 状态（含是否关闭） | ✅ `/issue_statuses.json` | `cache-<host>-status.json` | `RMX meta statuses --md` |
| 类型（跟踪器） | ✅ `/trackers.json` | `cache-<host>-tracker.json` | `RMX meta trackers --md` |
| 优先级 / 活动 | ✅ 枚举端点 | `cache-<host>-{priority,activity}.json` | `RMX meta priorities/activities` |
| 角色 | ✅ `/roles.json`（管理员） | 不发请求时缓存 | `RMX project members` |
| **完整工作流矩阵** | ❌ 无端点 | —— | 只能网页端管理员看 |
| 单条 issue 可流转目标 | ✅ `issue?include=allowed_statuses` | `wf-<host>.json`（观测） | `RMX meta workflow --md` |

`GET /workflows.json` 在本实例返回 **403**（该路由只服务管理员网页端 session）。所以完整矩阵（角色 × 跟踪器 × 状态）拿不到，`rmx` 不假装有，改为**观测式记录**：每次流转前读到的 `allowed_statuses` 按「跟踪器 + 当前状态」归档，形成本账号实际能走的路径。

```bash
RMX meta workflow --md                    # 已观测到的流转图
RMX meta workflow --tracker 任务 --md     # 只看某跟踪器
```

- 观测超过 24h 标「过期」——工作流改过就会漂，重跑一次流转即刷新
- 观测是**按账号角色**的：换人、换角色会得到不同的可去状态，这是正常现象
- 想补全：换不同跟踪器/不同状态的 issue 各跑一次 `issue transition --dry-run` 即可积累
