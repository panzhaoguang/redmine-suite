# 命令配方（cli-recipes）

`RMX` = redmine-suite 目录下的 `scripts/rmx`（Windows `scripts/rmx.cmd`；兜底 `python3 scripts/rmx.py`；装过 `RMX install` 后就是 `rmx`）。单条查/改见 SKILL.md 速查表，此处只列参数细节与组合用法。

## 查询

```bash
RMX me                                          # 我是谁、是否管理员
RMX project members 1 --md                      # 成员+角色（非管理员自动降级到 memberships）
RMX meta statuses --md                          # 状态/跟踪器/优先级/活动 枚举
RMX issue list --project 1 --status "*" --updated-since 2026-11-01 --limit 50
RMX issue list --project 1 --all                # 自动翻页全量（100/页）
RMX issue list --assigned me --compact --fields id,subject,status,assigned_to
RMX issue show 123 --include journals,children --brief
RMX time list --project 1 --from 2026-11-01 --to 2026-11-30 --md
RMX time summary --project 1 --by user --md     # --by day / project / user
RMX project versions 1 --md
```

## 写入

```bash
RMX issue update 123 --status "进行中" --note "备注" --assignee 10 --priority 3 --due 2026-12-31 --progress 60
RMX issue create --project 1 --subject "现货申报模块" --desc-file prd.md --yes
echo "长描述…" | RMX issue create --project 1 --subject "x" --desc-stdin --yes
RMX issue import --file plan.md --project 1 --yes --confirm-batch   # 父需求+子任务
RMX issue import --file plan.md --project 1 --resume                # 中断续跑
RMX issue bulk-update --ids 101,102,103 --assignee 10 --yes --confirm-batch
RMX time log --issue 123 --hours 1.5 --comment "联调" --activity 9 --yes
```

## 分析与报表

```bash
RMX issue tree --project 1 --md                 # WBS 树 + 进度（done_ratio 与加权进度并列）
RMX issue tree --id 100 --md                    # 单棵子树
RMX issue followup --project 1 --md             # 超期/无更新/未指派/子任务全完父未关
RMX project load 1 --md                         # 成员负载
RMX report project --project 1 --md
RMX report dept --projects 1,2,3 --md
RMX report product --project 1 --md
RMX digest daily --md                           # 另: weekly / overdue --force
```

## 配置、证书与排障

```bash
RMX setup                                       # 首次引导，非 TTY 输出 agent 协议
echo <KEY> | RMX config init --url https://redmine.corp.cn --ca-bundle ca.pem --api-key-stdin
RMX config update --url https://新地址            # 单项变更；交互式则逐项问答
RMX config show --show-source
RMX config test
RMX doctor
RMX install --dry-run                           # 预览把 rmx 短命令装到哪；--yes 执行，--dir 指定目录
RMX cert from-p12 user.p12 --yes                # 手动转 PEM（mtls 已含此步）
RMX mtls user.p12 --yes
RMX raw --method GET --path /issues.json --param project_id=1 --param status_id=open
echo '{"issue":{"subject":"改标题"}}' | RMX raw --method PUT --path /issues/123.json --body-stdin --dry-run
```

## 偏好与多实例

```bash
RMX prefs show                                  # 看/改常用项目、别名、快捷指令时才需要（别名解析自动生效）
RMX prefs refresh                               # 项目列表缓存（>7 天 stale 会提示）
RMX prefs set --default-project 1 --time-activity 9
RMX prefs alias add DR平台 1                     # 之后 --project DR平台 可用
RMX prefs shortcut add 今日待办 "issue list --assigned me --status open"
RMX run 今日待办 [-- 附加参数]
RMX --profile prod project list                 # 多 profile
```

## 写操作门禁语义

| 场景 | 行为 |
|---|---|
| `--dry-run` | 打印 method/path/payload（update 附当前值对比），不执行，exit 0 |
| TTY 无 `--yes` | 打印摘要，等 stdin 输入 `yes` |
| 非 TTY 无 `--yes` | exit 10 `CONFIRM_REQUIRED` |
| 批量 >5 条 | 还需 `--confirm-batch`，否则 exit 10 |
| 删除 | 只能 `raw --method DELETE`（同样过门禁） |
