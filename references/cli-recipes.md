# 命令配方（cli-recipes）

`RMX` = redmine-suite 目录下的 `scripts/rmx`（Windows `scripts/rmx.cmd`；兜底 `python3 scripts/rmx.py`）。单条查/改见 SKILL.md 速查表，此处只列参数细节与组合用法。

本文档由 AI 重构生成，随 2.0.0 核心化改造同步，需人工复核。

## 查询

```bash
RMX me                                          # 身份摘要（--full 看整包，api_key 仍脱敏）
RMX project list --md                           # 项目全量（--limit N 只取前 N 条）
RMX project show 1 --include trackers --md      # id 或 identifier 均可
RMX project members 1 --md                      # 成员与角色（memberships，非管理员可用）
RMX project versions 1 --md                     # 版本/里程碑（--status open|locked|closed|*）
RMX issue list --project 1 --status "*" --updated-since 2026-11-01 --limit 50
RMX issue list --project 1 --all                # 自动翻页全量
RMX issue list --assigned me --compact --fields id,subject,status,assigned_to
RMX issue show 123 --include journals,children  # 详情（--brief 摘要 / --full 原文）
RMX time list --project 1 --from 2026-11-01 --to 2026-11-30 --md
RMX meta statuses                               # statuses/trackers/priorities/activities
```

## 写入（先 dry-run，再加 --yes）

```bash
RMX issue create --project 1 --subject "标题" --tracker 1 --dry-run
RMX issue create --project 1 --subject "标题" --tracker 1 --desc-file prd.md --yes
echo "长描述…" | RMX issue create --project 1 --subject "x" --tracker 1 --desc-stdin --yes
RMX issue update 123 --assignee 10 --priority 3 --due 2026-12-31 --progress 60 --note "备注" --yes
RMX issue transition 123 --to "已解决" --yes      # --to 接状态 id 或名称，受工作流限制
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

## 配置、证书与排障

```bash
RMX setup                                       # 已配置回 already_configured；--force 重新引导
echo <KEY> | RMX config init --url https://redmine.corp.cn --ca-bundle ca.pem --api-key-stdin
RMX config update --url https://新地址            # 单项变更；Key 用 --api-key-stdin
echo <KEY> | RMX config update --api-key-stdin   # 只换 Key
RMX config show --show-source                   # 证据来源；Key 只显末 4 位
RMX config test                                 # 连通 + 认证
RMX config profiles                             # 多 profile 列表（--profile 指定）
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
