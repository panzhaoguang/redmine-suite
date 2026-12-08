# 命令配方（cli-recipes）

`RMX` 代指 `python3 <套件路径>/scripts/rmx.py`；Windows 一律 `py -3`。

## 快速单查单改（任何单条操作，无需角色）

```bash
# —— 项目 ——
RMX project list --md                          # 项目清单
RMX project show <id或identifier> --md         # 项目详情
RMX project update 1 --name "新名" --dry-run   # 改项目（需管理权限）：--desc/--is-public/--inherit-members
RMX project update 1 --name "新名" --yes
# —— 问题 ——
RMX issue show 123 --md                        # 单条详情（--include journals,children,relations）
RMX issue update 123 --status "进行中" --note "备注" --dry-run    # 改任意字段：--assignee/--priority/--due/--progress/--version
RMX issue update 123 --status "进行中" --note "备注" --yes
RMX issue transition 123 --to "已解决" --note "完成" --yes        # 改状态（自动校验 allowed_statuses）
RMX issue create --project 1 --subject "标题" --dry-run
RMX issue subtask --parent 123 --subject "子任务" --yes           # 加子任务
# —— 耗时 ——
RMX time log --issue 123 --hours 3.5 --comment "说明" --dry-run   # 记一条
RMX time log --issue 123 --hours 3.5 --comment "说明" --yes
RMX time list --issue 123 --md                 # 查这个 issue 的耗时
RMX time update 2 --hours 6 --comment "修正" --dry-run            # 改单条耗时：--spent-on/--activity/--issue/--user
RMX time update 2 --hours 6 --yes
# —— 我自己 ——
RMX me                                         # 我是谁
RMX issue list --assigned me --md              # 我的待办
```

写操作统一走 dry-run → 确认(--yes) → 审计门禁（见「写操作门禁语义」节）。

## 通用查询

```bash
RMX me                                    # 我是谁、是否管理员
RMX project list --md                     # 项目清单
RMX project members 1 --md                # 项目成员+角色（非管理员自动降级）
RMX meta statuses --md                    # 状态/跟踪器/优先级/活动 枚举
RMX issue list --project 1 --status open --assigned me --limit 50
RMX issue list --project 1 --all          # 自动翻页拉全量
RMX issue list --project 1 --status "*" --updated-since 2026-11-01
RMX issue show 123 --include journals,children,relations
RMX time list --project 1 --from 2026-11-01 --to 2026-11-30 --md
RMX time summary --project 1 --by user --md
RMX project versions 1 --md
```

## 需求录入场景（批量导入/需求池）

```bash
RMX issue create --project 1 --subject "现货申报模块" --desc-file prd.md --dry-run
RMX issue create --project 1 --subject "现货申报模块" --desc-file prd.md --yes
# 长描述走 stdin
echo "长描述…" | RMX issue create --project 1 --subject "x" --desc-stdin --yes
# 批量导入（父需求+子任务）
RMX issue import --file plan.md --project 1 --dry-run
RMX issue import --file plan.md --project 1 --yes --confirm-batch
RMX issue import --file plan.md --project 1 --resume   # 中断续跑
# 手工加子任务
RMX issue subtask --parent 100 --subject "校验规则" --yes
```

## 任务分解与跟进场景（健康度/催办）

```bash
RMX issue tree --project 1 --md
RMX issue tree --id 100 --md                # 单棵子树
RMX issue followup --project 1 --md         # 超期/无更新/未指派/子任务全完父未关
RMX issue transition 123 --to "Resolved" --note "自测通过" --dry-run
RMX issue bulk-update --ids 101,102,103 --assignee 10 --yes --confirm-batch
```

## 报工（个人）

```bash
RMX time activities                       # 活动类型 id
RMX time log --issue 123 --hours 1.5 --comment "联调" --dry-run
RMX time log --issue 123 --hours 1.5 --comment "联调" --yes
RMX time update 2 --hours 6 --comment "修正时长" --yes      # 改单条耗时（先 GET 原值对比预览）
RMX time summary --user me --from 2026-11-10 --to 2026-11-16 --by day
```

## 报表场景（跨项目/部门汇总）

```bash
RMX report project --project 1 --md
RMX report dept --projects 1,2,3 --md
RMX report product --project 1 --md
RMX report dev --md
RMX project load 1 --md
RMX member load 1 --md                     # 等价 project load
```

## 简报（定时）

```bash
RMX digest daily --md
RMX digest weekly --md
RMX digest overdue --md --force
```

## 配置与排障

```bash
RMX setup                                   # 首次引导（TTY 向导；非 TTY 输出 agent 引导协议）
echo <KEY> | RMX config init --url https://redmine.corp.cn --ca-bundle ca.pem --api-key-stdin
RMX config update                           # 变更地址/Key/CA/TLS（TTY 逐项问答，回车保持不变）
RMX config update --url https://新地址       # 非交互单项变更
RMX config show --show-source
RMX config test
RMX doctor
RMX config profiles
RMX raw --method GET --path /issues.json --param project_id=1 --param status_id=open
RMX raw --method PUT --path /issues/123.json --body-stdin --yes   # 兜底写操作（先 dry-run）
echo '{"issue":{"subject":"改标题"}}' | RMX raw --method PUT --path /issues/123.json --body-stdin --dry-run
```

## 个人偏好（prefs，存用户目录 prefs.json）

```bash
RMX prefs show                              # 会话开始先看：常用项目/别名/快捷指令/缓存新鲜度
RMX prefs refresh                           # 拉取项目列表缓存（超 7 天 stale 提醒刷新）
RMX prefs set --default-project 1 --time-activity 9
RMX prefs alias add DR平台 1                # 之后 --project DR平台 直接可用
RMX prefs shortcut add 今日待办 "issue list --assigned me --status open"
RMX run 今日待办 [-- 附加参数]              # 执行快捷指令（--md 等全局参数可透传）
RMX prefs clear --yes
```

## 多 profile

```bash
RMX --profile prod project list
RMX --profile test issue list --project 1
```

## 写操作门禁语义

| 场景 | 行为 |
|---|---|
| `--dry-run` | 打印 method/path/payload（update 附当前值对比），不执行，exit 0 |
| TTY 无 `--yes` | 打印摘要，stdin 等 `yes` |
| 非 TTY 无 `--yes` | exit 10 `CONFIRM_REQUIRED` |
| 批量 >5 条 | 还需 `--confirm-batch`，否则 exit 10 |
| 删除 | 只能 `raw --method DELETE`（同样过门禁） |
