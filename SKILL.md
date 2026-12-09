---
name: redmine-suite
version: 2.29.0
description: "Redmine 6.x 命令行工具（纯 Python 标准库、零依赖）：认证与证书（API Key、自签 CA、mTLS 客户端证书）、项目查询与基本信息/成员/版本维护、问题查询/新建/修改/流转/关闭/指派/备注/子任务/附件、耗时查询/登记/修改/删除、全局搜索、wiki 读写，参数支持 id 或名称。当用户提到 Redmine，或需要查/建项目、处理 issue、记录或核对工时、上传下载附件、改问题状态、搜索或编辑 wiki 页面时使用。"
---
# Redmine Suite

用纯 Python 标准库直接调 Redmine 6.x REST API，零第三方依赖。下文 `RMX` = 本技能目录下的 `scripts/rmx`（Windows 用 `scripts/rmx.cmd`；兜底 `python3 scripts/rmx.py`）。

若 `scripts/rmx` 报 Permission denied（工作副本可能丢了可执行位），直接用 `python3 scripts/rmx.py` 等价。

**范围约定**：只做 Redmine 原生的基础操作（数据读写、维度过滤、批量）。报表汇总、周报日报、部门绩效这类业务加工不在本技能内——需要时由上层业务技能自己组合 `time list --json` 等基础命令完成；Redmine 未提供 REST 端点的特性（如网页端书签）也不做客户端模拟。

**前置条件（换机器/换人先看）**：

- Python **3.8+**，纯标准库无第三方依赖（3.12 实测）；Windows 用 `py -3` 或 `python`，macOS/Linux 用 `python3`
- 需要能访问 Redmine 的地址；`openssl` 仅在 `cert from-p12` 与 `mtls` 一键配置时需要
- 目标版本：Redmine **6.x 实测**；5.x 的 `queries`/部分集合接口未验证，4.x 未验证
- 权限：管理员可用全部功能；普通账号少了「用户名单」与部分成员接口，`resolve user` 会自动退回项目成员
- 运行时目录默认 `~/.redmine-suite`（Windows 为 `%LOCALAPPDATA%\redmine-suite`），只读环境用 `REDMINE_SUITE_HOME` 指到可写目录
- **本机数据目录**：技能目录下的 `.local.env` 记录 `REDMINE_SUITE_HOME`（首次运行自动生成，可直接改；不提交、不打包）。优先级 `环境变量 > .local.env > 平台默认`；换机器或把数据放别处只改这一行，不用每次带环境变量
- **配置文件只有两个**：`config.json`（`profiles.<身份>` 存 url/TLS/证书路径/时区/中文名，`sites.<企业>` 存企业中文名与备注，可手写）与 `secrets.dat`（API Key）。企业信息改 `config update --site-name/--site-note`，换实例就是另一份
- **身份解析顺序**：`--profile` > `REDMINE_PROFILE` > `config.json` 的 `default_profile` > 唯一身份 > `default`。默认身份落盘在 `config.json`（`rmx config default <名字>` 设置，`rmx config default` 查看），程序启动就能读到，**平时不用每条命令都带 `--profile`**。**agent 在会话内切人只改环境变量**：`export REDMINE_PROFILE=<login>`（单条命令前加 `REDMINE_PROFILE=<login> RMX ...` 同样有效），优先级高于落盘默认；**不要为了切人去改 `config.json` 的 `default_profile`**（那是全局默认，会影响所有调用方），除非用户明确要求改默认。目录两级：`~/.redmine-suite/sites/<企业>/users/<login>/`——企业（一个 Redmine 网址）共用证书与实例枚举，用户之间凭据/账号级缓存/个人规则/审计各自独立；旧布局首次运行自动迁移，原件改名 `*.pre-2.19.bak` 保留
- 落地自检：`RMX doctor` 逐项报 python / config / credential / dns / tls / client_cert / openssl / rules / profile / timezone / auth / permission / api_enabled / version / clock / proxy（0 fail 才算通）

本版本保留**基础操作**及全部有原生 REST 端点的操作：认证与证书、项目查询/改基本信息/成员/版本、问题查改建、状态流转、子任务、耗时查记改、枚举、raw 兜底。纯客户端聚合类（报表、日报周报、任务树、负载、耗时汇总、常用项目偏好）不包含；批量报工/批量流转属基础操作，保留。

## 0. 意图直达

| 用户想要 | 直接执行 |
|---|---|
| 看项目 | `RMX project list --md` · `RMX project show 1 --md` |
| 项目配置一览 | `RMX project info 160 --md`（基础/跟踪器/模块/分类/成员/版本，缓存 1h）· `--section members` 只取一段 |
| 批量改状态 | `RMX issue transition --ids 10772,10773 --to 已解决 --note 完成 --yes`（逐条回报） |
| 改项目 / 成员 / 版本 | `RMX project update 1 --name 新名 --yes` · `RMX project members 1 --md` · `RMX project versions 1 --md` |
| 查问题 | `RMX issue list --project 1 --md`（默认只看未关闭）· `RMX issue show 123 --md` |
| 改问题 / 改状态 | `RMX issue update 123 --assignee 张三 --note 备注 --yes` · `RMX issue transition 123 --to 已解决 --yes` |
| 关闭 / 重开 / 指派 / 备注 | `RMX issue close 123 --yes` · `RMX issue reopen 123 --yes` · `RMX issue assign 123 --assignee 张三 --yes` · `RMX issue comment 123 --note "进展" --yes` |
| 建问题 / 子任务 | `RMX issue create --project 1 --subject 标题 --tracker 1 --yes` · `RMX issue subtask --parent 123 --subject 子任务 --yes` |
| 查部门/群组耗时 | `RMX time list --group 产品研发部 --spent-on 2026-12-08 --md`（必须带时间范围） |
| 批量报工 | `RMX time log --batch day.json --yes`（数组，元素 issue/hours/activity/comment/spent_on；默认查重） |
| 报工防重复 | `RMX time log --issue 123 --hours 2 --activity 开发 --comment 开发 --dedupe --yes`（同人同日同工时已存在则跳过并回报 existing） |
| 查 / 记 / 改耗时 | `RMX time list --issue 123 --from 2026-12-01 --to 2026-12-09 --md` · `RMX time log --issue 123 --hours 3.5 --comment 说明 --yes` · `RMX time update 54298 --hours 4 --yes` |
| 名称 → id | `RMX resolve project 示例` · `RMX resolve query A0` · `RMX resolve user zhangsan` |
| 用我保存的过滤条件 | `RMX query list --md` · `RMX issue list --query 'A1-我被指派的问题' --md` |
| 我的待办 | `RMX me` · `RMX issue list --assigned me --md` |
| 状态/跟踪器/优先级/活动枚举 | `RMX meta statuses` · `RMX meta activities` |
| 只要几个字段 | `RMX issue list --limit 20 --jq '.[].id'` · `RMX me -q .login` |
| 导 CSV | `RMX issue list --full --jq '.[] \| [.id, .status.name] \| @csv'` |
| 看附件 / 下载 | `RMX issue show 123 --include attachments` · `RMX attachments download 1186 -d ./dl` |
| 上传附件 | `RMX issue attach 123 --file ./shot.png --yes` |
| 搜索 | `RMX search "现货申报" --scope issues --limit 20 --md` |
| Wiki | `RMX wiki list 5` · `RMX wiki show 5 Home` · `RMX wiki save 5 Home --text-file a.md --yes` |
| 删除 | `RMX issue delete 123 --yes` · `RMX time delete 54298 --yes` · `RMX attachments delete 1186 --yes` |
| 其他端点兜底 | `RMX raw --path /issue_statuses.json` |

**本实例必填（先看再动手，改由管理员改 `rules.json`）**：报工必须带 `--issue`、`--activity` 与 `--comment`；改「已排期」必须给 `--assignee --start-date --due-date --cf 2=17`（来源）；改「已解决」必须给 `--cf 30=<A|B|C>`（评分）与 `--cf 25=<用户id>`（审核人）；建单带 `--cf 2=17`（来源，内部）或 `16`（外部）。缺项由本地 `RULE_VIOLATION` 拦下；当天合计超 12h 只在 `meta.warnings` 提醒、不阻断（真加班照样能记）。细节见 `references/instance-rules.md`。

写操作三态：`--dry-run` 预览 → 确认（TTY 输 yes，非交互加 `--yes`）→ 审计日志（每行带 `profile`，落在该身份的目录里）。

**参数写名称就行**：`--project demo-project|vpp-dr`、`--tracker 任务`、`--status 已解决`、`--priority 高`、`--activity 开发`、`--assignee 张三|me`、`--version v1.0.0`。解析不到会报 `UNKNOWN_NAME` 并列出可选值，多义报 `AMBIGUOUS_NAME`，绝不猜。

**默认不拉全量，先问范围**：
- 查耗时**必须先确认时间范围**（`--from/--to`，或 `--spent-on` 单日；TD 里说“上周/本月”就先换算成日期）。真机上不带范围全量 `time list` 是 5.3 万条、2.6 MB，会直接挤爆上下文。`--limit` 默认 25，`--all` 才是全量并最好配 `--from/--to`。
- `project list` 默认只给 `id/identifier/name/status/parent/updated_on` 且 25 条；要原始对象加 `--full`，要全量加 `--all`。结果按参数组合缓存 1 小时（`meta.cache.hit` 标明是否命中），Agent 可直接 Read `cache-<host>-projectlist.json`；`--refresh` 强制重取。
- `issue show / list` 默认摘要（`status/tracker/priority/assigned_to` 是名称字符串，描述截断 500 字），要原始结构或全文加 `--full`。
- 一律先窄后宽：先 `--limit`/时间窗/jq 取字段，不够再放开；拿不准就问用户要范围，不要默认全量。

**任务清单默认口径**：`issue list` 不带 `--status` 时只拉**未关闭**（`status_id=open`），空字符串也按 open 处理；要含已关闭必须显式 `--status '*'`（返回会在 `meta.status_filter` 与 `warnings` 里标明），只看已关闭用 `--status closed`。用户说「任务清单 / 我的待办 / 这周的任务」时按默认口径走，回答里注明「未关闭」；只有用户明确说「所有 / 含已关闭 / 查历史」才加 `--status '*'`。用 `--query` 时沿用已存查询自身的过滤，不再叠加默认口径，`meta.status_filter` 会显示成 `query:<id>`。

**已存查询优先**：Redmine 里保存的自定义查询（“我进行中的问题”这类）是用户自己的筛选口径，比临时拼参数更可信。用户说“我关注的那些”“按我设的视图”时，先 `RMX query list` 找 id/名称，再 `issue list --query <id|名称>`；已存查询自带的条件下，冲突的 `--status/--assigned` 等会被忽略并在 `meta.warnings` 说明。数字 id 原样可用，名称支持精确/忽略大小写/唯一子串。

**默认项目**：`RMX config update --default-project <id|identifier|名称>` 后，`issue create/list`、`time list` 不传 `--project` 时自动用它。

## 1. 配置（首次 / 变更）

1. `RMX setup`：已配置回 `already_configured`，否则输出引导步骤（`--json` 看 `status`）。
2. 写入（Key 走管道，永不进命令行）：`echo <KEY> | RMX config init --url https://<地址> --api-key-stdin`
3. 自检：`RMX doctor`；只看身份用 `RMX me`。
4. 换地址/Key/CA/客户端证书：`RMX config update [--url ... | --ca-bundle ...]`，Key 同走 `--api-key-stdin`。
5. **换人（多身份）**：每个身份各配一次 `RMX config init --profile <名字> --url ... --api-key-stdin`；之后所有命令显式带 `--profile <名字>`，随时切、无需重新登录。`RMX config profiles` 看在册身份，`RMX config show --profile <名字>` 看该身份指向哪个实例与目录（`data_dir`）。profile 名建议直接用 login，目录就是 `sites/<企业>/users/<login>/`。删掉某人：`RMX config rm --profile <名字>`；改名字（连同目录与凭据一起搬）：`RMX config rename <新名> --from <旧名>`。
   `--as <login>` 是**代查**（管理员专用，服务端可能静默忽略），不是换身份；换身份只认 `--profile`。
   想把中文名显示出来：`RMX config update --display-name 潘昭光`（只影响输出，如 `config show`、`profile show` 的身份行）。
   默认身份**同时有两处**：程序读 `config.json` 的 `default_profile`（`rmx config default` 维护，权威）；人/agent 的可读清单在 `~/.redmine-suite/identities.md`（首行 `default: <profile>`，rmx 不读，只给 agent 开场确认用）。新会话可直接 `rmx config show` 看当前是谁；用户当场指定别人时加 `--profile` 或 `config default` 改落盘默认。
6. mTLS（服务端报 `400 No required SSL certificate was sent` 才需要）：`RMX mtls <user.p12> --yes` 一步完成 p12→PEM→挂载→验证；加密私钥加 `--pass-stdin`。只转格式可用 `RMX cert from-p12`。

排障与证书细节见 `references/ca-and-tls.md`；Key 混入控制字符（带 Key 返回 400 且响应体为空）由 CLI 自动清洗，`key_sanitized` 回报。

## 2. 输出与判读

- 默认 JSON `{"ok":true,"data":...,"meta":{}}`；错误 `{"ok":false,"error":{code,message,status,hint,errors}}` 走 **stderr**
- **`--jq` / `-q` 内置过滤（不带外部 jq）**：支持 `.a.b`、`.[0]`、`.[-1]`、`.[0:3]`、`.[]`、管道 `|`、备选 `//`、`select(条件)`（`== != > >= < <= and or not`）、`map()`、`sort_by()`、`unique_by()`、`join()`、`first`/`last`、`[a, b]`、字面量、`length`、`keys`、`type`、`@csv`、`@tsv`。典型：`--jq '.[] | select(.status == "进行中") | [.id, .subject] | @csv'`字符串裸输出，其余一行一个紧凑 JSON；表达式非法在发请求前就报 `JQ_INVALID`（写操作不会只做一半）
- `--path -` 输出二进制时禁止配 `--jq/--fields`（报 `BINARY_STDOUT_CONFLICT`），先落盘再处理
- `raw` 默认 200KB 上限：列表按条截断并给 `meta.truncated/total/returned`，dict 超限报 `RESPONSE_TOO_LARGE`；`--max-bytes` 可调，0 不限
- 参数写错（缺值、未知选项）也是 JSON 错误信封 + 退出码 2，`error.code=BAD_ARGUMENTS`
- 部门维度：Redmine 没有「部门」字段，部门通常是**群组**。`time list --group <名称|id>` 会取群组成员逐个查同一时间窗再合并去重，`meta` 给 `members/hours_total/group_id`；必须带 `--from/--to` 或 `--spent-on`，否则报 `RANGE_REQUIRED`
- **时区口径**：`spent_on` 的「今天」按**服务器时区**算，不按客户端。首次确认服务器时区后固定下来：`rmx config update --server-tz +08:00`；随时核对用 `rmx meta timezone`（客户端/服务器各自时区与日期、是否同日）。未配置时按本地日期并在 `doctor` 里 warn；两边不同日时，涉及 `spent_on` 的写入请显式带 `--spent-on`
- **名单类信息不进对话**：项目/查询/群组/用户/枚举一律留在本机 `~/.redmine-suite/sites/<企业>/{cache,users/<login>/cache}/`，回答里只给结论或 id，**禁止把整表贴进上下文**。要 id 用 `RMX resolve <project|user|group|query> <名称>`（只回 `{kind,id,name}`）；要细节再 `show`
- **先读缓存，再查服务（省请求、省上下文）**：名单类数据都在本地，路径分两级——
  - 企业级：`~/.redmine-suite/sites/<企业>/cache/cache-<host>-<kind>.json`，`kind` = `status|tracker|priority|activity|custom_field`
  - 账号级：`~/.redmine-suite/sites/<企业>/users/<login>/cache/`，`kind` = `query|role|project|projectlist|user|group|members-<项目id>|proj-<项目id>`、`wf-<host>.json`
  - 文件结构 `{"v":2,"ts":<unix 秒>,"items":[...]}`。做法固定三步：
    1. 先 `Read` 文件：`v == 2` 且 `now - ts` 在可接受天数内（默认 7 天，`config update --agent-cache-days` 可改）→ **直接用**，回答里注明「取自本地缓存，X 前」；
    2. 文件不存在、`v` 不是 2、或已超期 → 跑对应命令取一次（结果会自动回写缓存）：枚举用 `meta statuses|trackers|priorities|activities`、自定义字段用 `profile refresh`、已存查询用 `query list`、按名字解析用 `resolve <project|user|group|query> <名称>`、项目配置用 `project info <id>`、项目列表用 `project list`（按 `--status/--include/--all/--limit` 组合各存一份，1 小时）；
    3. 拿不准新鲜度：`rmx cache status --md` 看各文件条数与年龄，`rmx cache sync --if-stale` 只刷过期的（没变化就一次请求都不发）。
  - 缓存只用于**读**：写操作前的 `rules show` / `profile show` 仍要跑（它们会把规则与缓存交叉校验）；`secrets.dat`、`audit.log` 不要读；名单只取需要的字段，别把整表贴进回答
- **本地缓存（一份文件，两种用法）**：状态/跟踪器/优先级/活动/自定义字段在**企业目录** `sites/<企业>/cache/`（同一实例所有人相同，共用一份）；已存查询/角色/项目/人员/成员/工作流观测在该用户的 `sites/<企业>/users/<login>/cache/`（本就随账号可见性变，混放会串）。rmx 自己取数**统一 1 小时**过期；Agent 直接 Read 的可接受天数由 `config update --agent-cache-days`（默认 7）决定，rmx 只报年龄不拦。判断「该填什么」先 `RMX profile show --md`（聚合摘要 + 必填自定义字段及其取值含义）
- **规则分层**：企业层 `sites/<企业>/rules.json`（实例级共用）+ 个人层 `sites/<企业>/users/<login>/rules.personal.json`（按身份），后者 `extra_require` 追加 / `require` 替换 / `limits` 覆盖 / `defaults.activity` 补默认；同一状态可按跟踪器细分（`transitions.<状态>.trackers.<跟踪器>.require`，`*` 兜底）；`rules show` 会把规则引用的状态名/跟踪器/字段 id 与缓存对一遍
- **工作流**：没有 REST 端点（`/workflows.json` 403），改为观测式缓存 `wf-<host>.json`——每次流转取到的 `allowed_statuses` 记成「跟踪器+当前状态 → 可去状态」，用 `RMX meta workflow --md` 查看
- **项目配置包**：`project info` 一次抓齐基础信息/跟踪器/模块/分类/成员/版本存 `cache-<host>-proj-<id>.json`（1h），`project members`、`project versions` 都读它，不再各自发请求
- **rmx 取数阈值统一 1 小时**（项目/查询/群组/用户/成员/枚举/字段同一阈值）：1h 内命中省一次请求，超时下次调用自动重取，不必手动 `--refresh`。文件结构 `{"v":2,"ts":时间戳,"items":[...]}`，结构升级自动失效
- 定时/批量场景用 `RMX cache sync --if-stale`：只刷过期的，没变化就一次请求都不发
- 过期或怀疑不新时 `RMX cache sync`（可 `--only project,user`）一次性刷新；日常业务命令（`issue list`、`time list` 等）会自动维护缓存，`project update` 成功会清项目缓存
- **按名字指派**：`--assignee` 可直接写姓名/login（`issue create|update|assign`、`subtask`），CLI 先按「项目成员（`members-<id>` 缓存，1h）→ 用户列表（管理员）」解析成 id 再发请求，解析不到只报错不发请求。指派对象必须是项目成员，所以只查成员是对的；普通账号读不到 `/users.json` 也不影响
- 名称解析先查缓存，解析不到会自动刷新一次；`--refresh` 全局强制重取
- `-o json|table|compact` 统一格式开关（`table` 即 `--md`，`compact` 即 `--compact`）；不支持 csv，用 `-o json --jq '...|@csv'`
- `--md` 人读表格（默认优先）；`--compact` 单行 JSON；`--fields id,subject,status` 只留指定字段；`--brief` 详情摘要；`--quiet` 省略 meta（`warnings` 始终保留）；`--full` 取原始对象（`issue show` 描述默认截断，`--max-desc` 可调）
- 摘要投影里 `status/tracker/priority/assigned_to` 是**名称字符串**（`.status`）；要对象结构加 `--full` 再用 `.status.name`
- 写终端时服务端文本里的控制符会被中和（`ESC` → `^[`、双向覆盖字符删除）；JSON 与管道输出保持原字节
- 退出码：0 成功 / 2 参数 / 3 认证 / 4 网络或 TLS / 5 权限 / 6 校验 422 / 10 需确认
- **只信 `ok` 与退出码**，不要从文字猜；`meta.warnings` 的降级与口径提示必须转述；统计必须带口径（open/closed/时间窗）
- 输出层统一脱敏：`api_key`/`password`/`token` 一类字段一律替换为 `***`；`me` 默认只回摘要，`--full` 才回整包（仍脱敏）

## 3. 安全红线

1. API Key 只从 stdin 或环境变量进入，永不进参数、文档、日志、聊天
2. 写操作必须走 dry-run → 确认 → 审计，不绕过
3. 删除走 `issue delete` / `time delete` / `attachments delete` / `wiki delete`（同样 dry-run + `--yes` 门禁）；其他删除只能 `raw --method DELETE`
4. 附件下载不覆盖已有文件（需 `--clobber`），拒绝以 `.` 开头的文件名（需 `--allow-hidden`）
5. `verify_tls=false` 视为异常，doctor 标 fail
6. 展示数字必须带口径，权限降级必须说明

## 4. 参考（按需加载，不要预读）

- 完整参数与用法：`references/cli-recipes.md`；**REST 端点事实唯一来源**：`references/api-endpoints.md`（枚举/工作流/403 这类端点层结论都记在那里，其他文档只引用不复述）
- 证书/mTLS 排障：`references/ca-and-tls.md`；凭据存放与脱敏：`references/credential-security.md`
- 企业必填规则（工时/流转/建单）：`references/instance-rules.md`；改规则 `RMX rules show|init|path`
- 代码结构：`scripts/rmx.py` 只放 parser 与分发；`scripts/lib/cli.py` 共享层（客户端、确认门禁、审计、归一、输出）；`scripts/cmd/{config,project,issue,time,misc}.py` 按领域实现。改某个命令只读对应文件
- `scripts/lib/client.py` 已内置分页、耗时分数兼容、权限降级；写解析前先读它
- `dev/` 不是技能产物：`dev/tests` 回归用例、`dev/mock` 桩服务器（安装由平台负责，无安装脚本）
