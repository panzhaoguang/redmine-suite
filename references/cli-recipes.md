# 命令配方（cli-recipes）

`RMX` = redmine-suite 目录下的 `scripts/rmx`（Windows `scripts/rmx.cmd`；兜底 `python3 scripts/rmx.py`）。单条查/改见 SKILL.md 速查表，此处只列参数细节与组合用法。
## 目录

- 查询
- 名称解析（不必先查 id）
- 项目配置包
- 批量改状态
- 批量报工（一次写完一天）
- 名称 → id：只取需要的
- 按部门/群组查耗时
- 本地缓存与刷新
- 工作流（观测）
- 企业自定义信息（同一份缓存，两个阈值）
- 企业必填规则（rules.json）
- 时区与「服务器今天」
- 已存查询（自定义 filter）
- 过滤与格式（--jq / -o）
- 写入（先 dry-run，再加 --yes）
- 项目基本信息修改（需管理权限）
- 附件
- 搜索与 Wiki
- 删除
- 配置、证书与排障
- 写操作门禁语义

## 查询

```bash
RMX me                                          # 身份摘要（--full 看整包，api_key 仍脱敏）
RMX project list --md                           # 项目列表（默认 25 条摘要，结果缓存 1 小时）
RMX project list --all --md                     # 全量；同时刷新按名字解析用的 project 缓存
RMX project list --refresh                      # 强制重取，不吃缓存
RMX project show 1 --include trackers --md      # id 或 identifier 均可
RMX project members 1 --md                      # 成员与角色（memberships，非管理员可用）
RMX project versions 1 --md                     # 版本/里程碑（--status open|locked|closed|*）
RMX issue list --project 1 --md                      # 默认只看未关闭（status_id=open）
RMX issue list --project 1 --status "*" --updated-since 2026-11-01 --limit 50   # 含已关闭，必须显式给 *
RMX issue list --status closed                       # 只看已关闭
RMX issue list --project 1 --all                # 自动翻页全量
RMX issue list --assigned me --compact --fields id,subject,status,assigned_to
RMX issue show 123 --include journals,children  # 详情（--brief 摘要 / --full 原文）
RMX time list --project 1 --from 2026-11-01 --to 2026-11-30 --md
RMX meta statuses                               # statuses/trackers/priorities/activities
```

## 名称解析（不必先查 id）

```bash
RMX issue create --project demo-project --subject "x" --tracker 任务 --assignee 张三 --priority 高  # 姓名自动解析
RMX issue list --project vpp-dr --tracker 需求 --status 进行中
RMX time log --issue 123 --hours 2 --activity 开发 --user 张三
RMX project show 企业门户            # id / identifier / 名称 都行
RMX config update --default-project demo-project    # 之后可以不写 --project
```

找不到会报 `UNKNOWN_NAME`（hint 里列可选值），多义报 `AMBIGUOUS_NAME`。
用户解析：普通账号走项目成员；管理员再兜底 `/users.json`；`me` 表示当前账号。

## 项目配置包

```bash
RMX project info 160 --md          # 基础信息 + 跟踪器 + 模块 + 分类 + 成员 + 版本（缓存 1h）
RMX project info 160 --section members --jq 'length'
```

- `proj-<id>` 缓存文件含六类数据，`project members`、`project versions` 共用它，避免重复请求

## 批量改状态

```bash
RMX issue transition --ids 10772,10773 --to 已解决 --note 完成 --dry-run
RMX issue transition --ids 10772,10773 --to 已解决 --note 完成 --yes
```

- 逐条先取 `allowed_statuses` 校验工作流，不可达的记 `TRANSITION_NOT_ALLOWED` 并跳过
- 结果按 id 逐条回报，`meta` 给 `updated/failed`；有失败退出码 6、`BATCH_PARTIAL`，成功的保留

## 批量报工（一次写完一天）

```bash
cat day.json
# [{"issue":10772,"hours":2,"activity":"开发","comment":"开发"},
#  {"issue":10743,"hours":1,"activity":"测试","spent_on":"2026-12-08"}]

RMX time log --batch day.json --dry-run      # 先看会写成什么
RMX time log --batch day.json --yes          # 默认查重：已存在同人同日同工时则跳过
RMX time log --batch day.json --yes --no-dedupe   # 确实要记两条时
```

- 元素字段：`issue`（必填）、`hours`（必填）、`activity`（名称或 id）、`comment`（≤255）、`spent_on`（默认今天）
- 单条失败不中断：结果按 `index` 逐条回报，`meta` 给 `written/skipped/failed`；有失败时退出码 6、`BATCH_PARTIAL`
- 批量默认开启查重（`--dedupe`），单条模式默认关闭

## 名称 → id：只取需要的

```bash
RMX resolve project 示例          # {"kind":"project","id":160,"name":"demo-project"}
RMX resolve query A0             # {...,"id":65}
RMX resolve user zhangsan --project 160
RMX resolve group 创新部
```

只回三个字段，用于「我要拿一个 id」的场景；不要为了一个 id 去 `project list` 拉整表。`project list` 只在用户明确要「列一下项目」时用，默认 25 条摘要。

## 按部门/群组查耗时

Redmine 的工时接口只能按人/项目/问题过滤，没有群组维度；CLI 用「取群组成员 → 逐人查 → 合并去重」实现：

```bash
RMX time list --group 产品研发部 --spent-on 2026-12-08 --md
RMX time list --group 产品研发部 --from 2026-12-01 --to 2026-12-07 --jq '[.[] | .hours_value] | length'
```

- 必须带时间范围（`--from/--to` 或 `--spent-on`），否则报 `RANGE_REQUIRED`（避免扫全库）
- `meta`：`members`（成员数）、`hours_total`（合计工时）、`group_id`、`range`
- 成员逐个查询，N 个成员 = N 次请求；成员名单来自 `/groups.json` + `/groups/:id.json?include=users`（群组列表缓存 24h）
- 输出每条带 `user_name`，便于分组统计

## 本地缓存与刷新

缓存策略、寿命与「名单不进对话」的原则见 SKILL.md §2；这里只列命令与文件落点。

```bash
RMX cache path                      # 缓存目录
RMX cache status --md               # 条数 / 年龄 / TTL / 是否过期
RMX cache sync                      # 全部强制刷新
RMX cache sync --only project,user  # 只刷指定类型
RMX cache sync --if-stale           # 只刷过期的（定时任务用）
RMX --refresh issue list ...        # 单次绕过缓存
```

- 文件命名 `cache-<host>-<kind>.json`（项目成员、项目配置包再带 id），结构 `{"v":2,"ts":…,"items":[…]}`，可直接 Read
- `RMX project update` 成功会清项目缓存；解析失败自动刷新一次，新建项目/查询后立刻可用
- 缓存只服务名称解析，任何读写仍走服务器；不确定是否最新就 `--refresh`

## 工作流（观测）

```bash
RMX meta workflow --md                 # 跟踪器 + 当前状态 → 可去状态（本账号视角）
RMX meta workflow --tracker 任务 --md
```

- 完整工作流矩阵没有 REST 端点（`/workflows.json` → 403），只能靠 `allowed_statuses` 观测积累
- 记录在 `cache/wf-<host>.json`，超过 24h 标过期

## 企业自定义信息（同一份缓存，两个阈值）

```bash
RMX cache status --md      # 每类条数/年龄；两列：rmx 是否需重取、Agent 是否还能用
RMX profile show --md      # 聚合摘要 + 必填自定义字段（17=内部/16=外部 这种）
RMX profile show --full    # 全量明细
RMX profile refresh        # 立刻重抓状态/类型/优先级/活动/字段/查询/角色
```

- 存储：实例枚举在 `sites/<企业>/cache/`，账号相关的在 `sites/<企业>/users/<login>/cache/`，文件名 `cache-<host>-<kind>.json`，不另存副本
- `rmx` 取数 1 小时；Agent 直接 Read 可接受天数默认 7，`config update --agent-cache-days N` 改
- 项目成员/配置包按项目分文件：`members-<pid>.json` / `proj-<pid>.json`
- 见过的人按项目分文件：`people-<pid>.json`（`issue list`/`issue show` 自动记录指派人、作者、关注者、评论人），按名字指派时作兜底名单

## 企业必填规则（rules.json）

```bash
RMX rules init              # 企业层 + 个人层模板 + 企业信息快照，一次到位
RMX rules personal           # 单独建/重建个人层模板（追加/覆盖企业层）
RMX rules show --md     # 当前生效的必填规则
RMX rules init          # 写入本实例默认规则（已存在需 --force）
RMX rules path          # rules.json 路径
```

- 报工缺 issue/活动/备注、流转缺必填字段时，本地直接报 `RULE_VIOLATION`（退出码 6），不发请求
- 当天合计超 `limits.daily_hours`（默认 12）只进 `meta.warnings`，不阻断
- 流转可顺带补字段：`--assignee` / `--start-date` / `--due-date` / `--cf <id>=<值>`
- 删掉 rules.json 即关闭本地预校验；内容与含义见 `references/instance-rules.md`

## 时区与「服务器今天」

```bash
RMX config update --server-tz +08:00   # 确认一次，写进 config；spent_on 的今天按它算
RMX meta timezone --md                 # 客户端/服务器时区、各自今天、是否同日
RMX doctor                             # timezone 项：未配置 warn，跨日 warn
```

- 来源优先级：`server_tz` 配置 > 24h 内的实测（报工回填的 spent_on）> 本地日期（标 `local-assumed`，不假装确定）
- 实测只用于校正，前提是报工没显式给 `--spent-on`——那时服务端回填的就是服务器今天
- 两边不同日时，查重窗口会错一天，写 `spent_on` 一律显式给日期

## 已存查询（自定义 filter）

Redmine 里保存的查询可以直接当过滤器用，不用自己拼条件：

```bash
RMX query list --md                       # 列出可见的已存查询（id/名称/公开/项目）
RMX query list --project 160 --md         # 附带该项目可见的查询
RMX issue list --query 65 --md            # 按 id
RMX issue list --query 'A1-我被指派的问题' --md   # 按名称（唯一子串即可）
RMX issue list --query 65 --all --jq '[.[].id]'   # 全量拿 id，再按需取详情
```

- 已存查询自带筛选条件：`--status/--assigned/--tracker/--priority/--cf/--updated-since/--due-before` 会被忽略，并在 `meta.warnings` 提示
- 未显式传 `--project` 时，默认项目不会叠加到已存查询上（避免范围被悄悄缩小）
- 返回 `meta.query_id` 便于核对用的是哪条查询

## 过滤与格式（--jq / -o）

```bash
RMX issue list --limit 20 --jq '.[].id'                    # 只要 id，一行一个
RMX me -q '.login'                                          # 取单字段
RMX issue list --project 160 -q 'length'                    # 条数
RMX issue list --full --jq '.[] | [.id, .status.name, .subject] | @csv'
RMX issue list --full --jq '.[] | [.id, .subject] | @tsv'
RMX issue list --limit 2 -o table                           # 同 --md
RMX issue list --limit 2 -o compact                         # 单行 JSON
```

支持子集：`.a.b`、`.[0]`、`.[-1]`、`.[0:3]`、`.[]`、`|`、`//`、`select(...)`（== != > >= < <= and or not）、`map(...)`、`sort_by(...)`、`unique_by(...)`、`join(...)`、`first`、`last`、`length`、`keys`、`type`、`[a, b]`、字面量、`@csv`、`@tsv`。

常用写法：

```bash
RMX issue list --limit 50 --jq '.[] | select(.status == "进行中") | [.id, .subject] | @csv'
RMX time list --from 2026-12-01 --to 2026-12-09 --jq '[.[] | .hours_value] | length'
RMX issue list --limit 50 --jq 'sort_by(.updated_on) | last | .id'
RMX issue show 1 --brief --jq '.due_date // "未设置"'
```

`//` 是「左值为 null 才取右值」，不是布尔或；管道优先级最低，`a // b | c` 等于 `(a // b) | c`。
不支持算术/条件/group_by；表达式非法在发请求前报 `JQ_INVALID`（写操作不会执行一半）。
默认摘要投影里 `status` 已是名称字符串；要 `.status.name` 先加 `--full`。

## 写入（先 dry-run，再加 --yes）

```bash
RMX issue create --project 1 --subject "标题" --tracker 1 --dry-run
RMX issue create --project 1 --subject "标题" --tracker 1 --desc-file prd.md --yes
echo "长描述…" | RMX issue create --project 1 --subject "x" --tracker 1 --desc-stdin --yes
RMX issue update 123 --assignee 张三 --priority 3 --due 2026-12-31 --progress 60 --note "备注" --yes   # 姓名/login/id 均可，先解析成 id
RMX issue transition 123 --to "已解决" --yes      # --to 接状态 id 或名称，受工作流限制
RMX issue close 123 --yes                        # 自动挑 is_closed 状态（优先 已解决/已关闭）
RMX issue reopen 123 --yes                       # 自动挑非关闭状态
RMX issue assign 123 --assignee 张三 --yes        # 姓名/login/id/me
RMX issue comment 123 --note "进展" [--private] --yes
RMX issue subtask --parent 123 --subject "子任务" --tracker 6 --yes   # 不传 --project 时继承父任务项目
RMX time log --issue 123 --hours 1.5 --comment "联调" --activity 9 --yes
RMX time log --project 1 --hours 2 --spent-on 2026-12-08 --yes   # --issue 与 --project 二选一
RMX time update 54298 --hours 4 --comment "联调" --yes             # 先 GET 原值做对比预览
```

## 项目基本信息修改（需管理权限）

```bash
RMX project update 1 --name "新名" --desc "新描述" --dry-run     # 先预览 current → payload
RMX project update 1 --no-is-public --yes                        # 转私有
RMX project update 1 --inherit-members --yes                     # 继承父项目成员
```

## 附件

```bash
RMX issue show 123 --include attachments          # 拿到附件 id/filename/filesize
RMX attachments get 1186                          # 元数据（content_url）
RMX attachments download 1186 -d ./dl             # 按服务端文件名保存
RMX attachments download 1186 --path ./a.png      # 指定路径
RMX attachments download 1186 --path - > a.png    # 流到 stdout
RMX issue attach 123 --file ./shot.png [--file b.log] --yes   # 上传并关联
RMX attachments delete 1186 --yes
```

下载不会覆盖已有文件（要覆盖加 `--clobber`）；以 `.` 开头的文件名默认拒绝（`--allow-hidden` 放行）。

## 搜索与 Wiki

```bash
RMX search "现货申报" --scope issues --limit 20 --md
RMX search "评审" --scope wiki --project 5
RMX wiki list 5                       # 页面索引
RMX wiki show 5 Home
RMX wiki save 5 Home --text-file home.md --comments "补充运维章节" --yes
RMX wiki save 5 新页面 --text-stdin --yes
RMX wiki delete 5 Home --yes
```

wiki 404 多半是项目没勾选「Wiki」模块，报错里会直接提示。

## 删除

```bash
RMX issue delete 123 --dry-run       # 先看 method/path
RMX issue delete 123 --yes
RMX time delete 54298 --yes
```

## 配置、证书与排障

```bash
RMX setup                                       # 已配置回 already_configured；--force 重新引导
echo <KEY> | RMX config init --url https://redmine.corp.cn --ca-bundle ca.pem --api-key-stdin
RMX config update --url https://新地址            # 单项变更；Key 用 --api-key-stdin
RMX config update --display-name 潘昭光            # 给身份加中文名（只影响输出）
RMX config update --site-name 太原安泰智能科技       # 企业中文名，写进 config.json 的 sites.<企业>
RMX config update --site-note "内部 Redmine"        # 企业备注，可与 --site-name 并用
RMX config rename panzhaoguang --from default     # 改身份名：配置键、目录、凭据条目一起搬
RMX config default panzhaoguang                   # 设【全局】默认身份（写 config.json；会影响所有调用方，用户明确要求时才改）
RMX config default                                # 看默认身份与当前解析结果
REDMINE_PROFILE=ai RMX me                          # 会话内切人：只影响这次/这段 shell，agent 默认用这个
export REDMINE_PROFILE=ai                           # 同一 shell 后续命令都按 ai
echo <KEY> | RMX config update --api-key-stdin   # 只换 Key
RMX config show --show-source                   # 证据来源；Key 只显末 4 位
RMX config test                                 # 连通 + 认证
RMX config profiles                             # 在册身份列表（所有命令用 --profile 指定）
RMX doctor                                      # 配置/凭据/TLS/mTLS/认证/权限/版本
RMX cert from-p12 user.p12 --pass-stdin         # 手动转 PEM
RMX mtls user.p12 --pass-stdin --yes            # 一步：转 PEM + 挂载 + 验证
RMX raw --method GET --path /issues.json --param project_id=1 --param status_id=open
echo '{"issue":{"subject":"改标题"}}' | RMX raw --method PUT --path /issues/123.json --body-stdin --dry-run
```

## 写操作门禁语义

| 场景 | 行为 |
|---|---|
| `--dry-run` | 打印 method/path/payload（update 附当前值对比），不执行，exit 0 |
| TTY 无 `--yes` | 打印摘要，等 stdin 输入 `yes` |
| 非 TTY 无 `--yes` | exit 10 `CONFIRM_REQUIRED` |
| 删除 | 只能 `raw --method DELETE`（同样过门禁） |
| 422 校验错 | exit 6，`error.errors` 原样透传 |
