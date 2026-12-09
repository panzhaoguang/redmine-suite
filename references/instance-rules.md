# 企业实例规则（必填项与流转约束）

> 按需加载：**第一次在本实例上建单/报工/改状态前读一遍**。规则是各家自己配的，换实例就会变。

Redmine 的「必填」来自三处：自定义字段的 `is_required`、工作流配置、以及插件或服务端脚本。这些都不在 REST 响应里说明，**只有提交失败才知道**（422，缺哪个字段还不一定说清）。所以 `rmx` 把它们记在本地 `rules.json` 里，发请求前先判一次。

## 目录

- 本实例已知约束（2026-12 核实）
- 按规则写命令
- 两层规则：企业层 + 个人层（含按跟踪器细分）
- 数据存在哪、多久算旧
- 怎么改
- 换到别的 Redmine 怎么摸清规则
- 注意
- 状态、类型与工作流

## 本实例已知约束（2026-12 核实）

| 动作 | 必填 | 说明 |
|---|---|---|
| 提交工时 `time log` | **issue + 活动 + 备注** | 缺任一被服务端拒；本地先拦。备注可以各不相同（不同事各记一条） |
| 单日工时合计 > 12h | 只提醒 | `meta.warnings` 提示，不阻断 |
| 改为「已排期」 | **指派人 + 开始日期 + 结束日期 + 来源** | `assigned_to_id` / `start_date` / `due_date` / 自定义字段 2 |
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

# 排期：指派人 + 起止日期 + 来源，一次给全
RMX issue transition 10772 --to 已排期 --assignee me \
    --start-date 2026-12-10 --due-date 2026-12-20 --cf 2=17 --yes

# 解决：评分走 --cf 30=<A|B|C>，审核人走 --cf 25=<用户id>
RMX issue transition 10772 --to 已解决 --cf 30=A --cf 25=77 --yes

# 建单记得带来源
RMX issue create --project 160 --tracker 任务 --subject "标题" --cf 2=17 --yes
```

缺字段时不会发请求，直接报：

```json
{"ok": false, "error": {
  "code": "RULE_VIOLATION",
  "message": "改为「已排期」还缺：指派人、开始日期、结束日期、来源",
  "hint": "随流转一起给：--assignee / --start-date / --due-date / --cf <字段id>=<值>；规则来自 …/rules.json"
}}
```

退出码 `6`（校验失败），与 422 同一档——脚本不必区分「本地拦的还是服务端拒的」，都按「补齐重试」处理。

## 两层规则：企业层 + 个人层

```bash
RMX rules init                 # 首次：写企业层默认值 + 个人层模板 + 企业信息快照
RMX rules init --offline       # 只写规则/模板，不连服务器
RMX rules init --no-personal   # 不动个人层
RMX rules personal             # 单独重建个人层模板（含 --force 覆盖）
RMX rules show --md            # 生效规则 + 每项来源（enterprise / personal）
RMX rules path                 # 三个路径：企业层 / 个人层 / 快照
```

| 层 | 文件 | 谁维护 | 作用 |
|---|---|---|---|
| 企业层 | `~/.redmine-suite/rules.json` | 管理员/实施 | 实例硬约束，所有人的基线 |
| 个人层 | `~/.redmine-suite/rules.personal.json` | 你自己 | 追加或覆盖，**不改企业基线** |

合并口径（`rules show` 的「来源」列会标出来）：

| 写法 | 效果 |
|---|---|
| `transitions.<状态>.extra_require` | 追加到企业层之后（去重保序） |
| `transitions.<状态>.require` | **整段替换**企业层的该状态列表 |
| `limits.daily_hours` | 覆盖上限（企业 12，你写 8 就按 8 提醒） |
| `defaults.activity` | CLI 没给 `--activity` 时按它补，并在 `meta.warnings` 注明 |

### 按跟踪器细分

同一个状态在不同跟踪器下要求不一样时（最常见的例子：缺陷不用填来源），写 `trackers` 子块：

```json
{
  "transitions": {
    "已排期": {
      "require": ["assigned_to", "start_date", "due_date", "custom_field:2"],
      "trackers": {
        "缺陷": {"require": ["assigned_to", "start_date", "due_date"]},
        "*":   {"extra_require": []}
      }
    }
  }
}
```

- 命中 `trackers.<跟踪器>` 时，**该块替换**基础 `require`；块内写 `extra_require` 则追加
- 键 `"*"` 是所有跟踪器的兜底（没有专属块时用它）
- 跟踪器名与 `rmx meta trackers` 一致；改名后要同步，否则退回基础规则
- `rules show --md` 会把它们分成「改「已排期」·缺陷 覆盖 / 追加」两类显示

个人层示例（「我这个人要求报工填工时，上限按 8 小时，默认活动=开发」）：

```json
{
  "time_log": {"extra_require": ["hours"]},
  "limits": {"daily_hours": 8},
  "defaults": {"activity": "开发"}
}
```

删除个人层就回到只用企业规则；**企业层删掉且个人层也没写 = 完全不做本地预校验**。

## 数据存在哪、多久算旧

所有「这台服务器长什么样」的数据都存在**同一个目录**，纯 JSON，Agent 可以直接 Read：

```
~/.redmine-suite/cache/cache-<host>-<kind>.json
  kind = project / query / group / user / status / tracker / priority
         activity / custom_field / role
         members-<项目id> / proj-<项目id>（这两类按项目分文件）
~/.redmine-suite/cache/wf-<host>.json        工作流（观测式，见下节）
~/.redmine-suite/rules.json                  企业必填规则
~/.redmine-suite/rules.personal.json         个人规则
```

**两个阈值，对所有类型一致，不是两套数据：**

| 使用方 | 门限 | 说明 |
|---|---|---|
| `rmx` 命令自己取数 | **1 小时** | 命令要「现在」的数据；超过 1h 下次调用自动重取 |
| Agent 直接 Read 缓存 | **7 天（可配）** | 看的是实例配置，7 天内足够稳；不必跟着 1h 节奏刷 |

也就是说：同一份文件，`rmx` 觉得过期了会去重取并原地覆盖，Agent 手里那份最多能用到 7 天。文件永远在磁盘上，不会被删。

```bash
RMX cache status --md     # 每类的条数 / 年龄 / rmx 是否需重取 / Agent 是否还能用
RMX profile show --md     # 聚合摘要：各类条数 + 必填自定义字段（含取值含义）
RMX profile show --full   # 全量明细
RMX profile refresh       # 立刻把这 7 类重抓一遍（管理员刚改过枚举时用）
```

- `custom_field` 缓存里有 `is_required`、`field_format`、`possible_values`（含中文 label，如 `17=内部`），判断「该填什么」看它
- `role` 需要管理员权限，普通账号抓不到就留空，不影响其它项
- 超过阈值，`doctor` 与 `rules show` 会提醒一次（只是提醒，不阻断）

**阈值是给 Agent 看的，不是 rmx 的硬门限**——rmx 永远 1 小时取数，Agent 看到年龄和阈值自己决定要不要刷新：

```bash
RMX config update --agent-cache-days 14   # 改成 14 天
RMX config update --clear-agent-cache-days  # 回到默认 7 天
RMX cache status --md     # 「Agent 可读」列会显示 14天内可用 / 过期
```

## 怎么改

结构：

```json
{
  "version": 1,
  "time_log": {"require": ["issue", "activity", "comment"]},
  "transitions": {
    "已排期": {"require": ["assigned_to", "start_date", "due_date", "custom_field:2"]},
    "已解决": {"require": ["custom_field:30", "custom_field:25"]}
  },
  "labels": {"custom_field:30": "评分（自定义字段 30）"}
}
```

- `require` 里可写：`issue`、`activity`、`comment`、`hours`、`assigned_to`、`start_date`、`due_date`、`custom_field:<id>`
- `transitions` 的键是**状态名称**（与 `rmx meta statuses` 一致），值是该状态的必填项
- `labels` 只影响报错文案，可随意改
- `rules show` 会把规则引用的状态名 / 跟踪器名 / 自定义字段 id 与缓存对一遍：管理员改名或删字段后，规则会静默不命中，这里会直接点名（`unknown_status` / `unknown_tracker` / `unknown_field`）
- **只删企业层 `rules.json`、且没有个人层** 即关闭本地预校验（回到「发出去让服务端拒」的老行为）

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
