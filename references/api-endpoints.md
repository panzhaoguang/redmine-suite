# Redmine 6.x REST API 速查（2026-11 依据 redmine.org 官方 wiki 核实）

## 目录

- 认证
- 枚举、自定义字段、已存查询、工作流
- 6.x 相对 5.x 的变更

## 认证

- Header：`X-Redmine-API-Key: <40位hex>`（套件固定用此方式，key 永不进 URL）
- 前提：管理员在「管理 → 配置 → API」勾选 **启用 REST web service**，否则 406
- 代查：`X-Redmine-Switch-User: <login>` **仅管理员账号生效**，普通账号被静默忽略；login 无效/停用返 412

## 分页

- 默认 25，最大 `limit=100`；支持 `offset`/`limit`/`page`（`offset` 优先）
- 响应含 `total_count`/`offset`/`limit`
- 翻页期间数据漂移会漏取/重叠 → 稳定排序 `sort=id` + 增量时间过滤

## /issues.json（GET 过滤器）

| 参数 | 说明 |
|---|---|
| `project_id` / `subproject_id` | `subproject_id=!*` 排除子项目 |
| `status_id` | `open`（**默认**）/ `closed` / `*`（全部）/ 具体状态 id |
| `assigned_to_id` | 用户 id 或 `me` |
| `tracker_id` / `priority_id` / `author_id` / `parent_id` / `issue_id` | id（issue_id 支持逗号多值） |
| `cf_x` | 自定义字段 x（需管理员在字段设置勾选「用作过滤器」），`~值` 模糊 |
| `created_on` / `updated_on` | 范围语法（须 URL 编码）：`>=2026-01-01` → `%3E%3D...`；区间 `><d1\|d2` |
| `sort` | `updated_on:desc,id` |
| `include` | **列表仅支持 `attachments`、`relations`**（journals 只在单条详情） |

## /issues/:id.json

- `include=` 单条支持：`children, attachments, relations, changesets, journals, watchers, allowed_statuses`(5.0+)
- 创建 `POST /issues.json` 字段：`project_id, tracker_id, status_id, priority_id, subject, description, category_id, fixed_version_id, assigned_to_id, parent_issue_id, custom_fields, watcher_user_ids, is_private, estimated_hours`
- 更新 `PUT /issues/:id.json`：同上 + `notes` / `private_notes`
- 422 校验错响应体：`{"errors": ["..."]}`（必须透传给用户）

## /time_entries.json

- GET 过滤：`user_id`(含 `me`)、`project_id`、`spent_on`、`from`、`to`、`limit`、`offset`
- **没有聚合端点**，汇总必须客户端做
- 创建 `POST`：`hours`（**数字**，如 `1.5`）+ `issue_id` 或 `project_id` 二选一；`activity_id` 无默认活动时必填；`comments` ≤255；`user_id` 可代他人报工（需权限）
- `hours` 读取兼容：`0.25`（float）、`"1.5"`（str）、`"8/1"`（6.0.0/6.0.1 Rational 分数串）——`lib/num.py::parse_hours` 统一处理
- 修改 `PUT /time_entries/:id.json`：字段同创建（均可选，只改传入项）；CLI 对应 `time update`，先 GET 原值做对比预览

## /projects.json

- `include`: `trackers, issue_categories, enabled_modules, time_entry_activities, issue_custom_fields`
- ⚠️ 6.0.0/6.0.1 忽略 `offset`/`limit` 一次返回全部（6.0.2 修复）——翻页终止必须判空页
- 修改 `PUT /projects/:id.json`：`name`/`description`/`is_public`/`inherit_members`（需管理权限）；CLI 对应 `project update`

## 成员 / 版本

| 端点 | 说明 |
|---|---|
| `GET /projects/:id/memberships.json` | 项目成员与角色，项目成员即可读（普通账号的主要降级路径） |
| `GET /projects/:id/versions.json` | 版本/里程碑，`status=open\|locked\|closed\|*`，非分页风格 |
| 版本字段 | `name, status, sharing, due_date, description, estimated_hours, spent_hours` |

## 附件 / 搜索 / Wiki

| 端点 | 说明 |
|---|---|
| `GET /attachments/:id.json` | 元数据；`content_url` 是完整地址，下载要带同一个 `X-Redmine-API-Key` |
| `POST /uploads.json` | 请求体为文件原始字节，`Content-Type: application/octet-stream`，返回 `upload.token` |
| `PUT /issues/:id.json` | `{"issue":{"uploads":[{"token","filename","content_type"}]}}` 关联附件 |
| `DELETE /attachments/:id.json` | 删除附件（Redmine 5.0+） |
| `GET /search.json` | `q` + `scope`(issues/wiki/news/messages/documents/changesets) + `project_id` + `limit`/`offset` |
| `GET /projects/:id/wiki/index.json` | 页面索引，非分页 |
| `GET\|PUT /projects/:id/wiki/:title.json` | PUT 更新；不存在返回 404，改用 `POST /projects/:id/wiki.json` 新建 |
| `DELETE /projects/:id/wiki/:title.json` | 删除页面 |

## /users/current.json

- 自己：`GET /users/current.json`（`include=memberships` 拿角色字典）
- ⚠️ 管理员账号响应含 `api_key` 明文 —— CLI 输出层统一脱敏为 `***`

## 枚举、自定义字段、已存查询、工作流

| 端点 | 实况（本实例 2026-12 实测） |
|---|---|
| `GET /issue_statuses.json` | 200，`{id,name,is_closed}` |
| `GET /trackers.json` | 200，`{id,name}` |
| `GET /enumerations/issue_priorities.json` | 200 |
| `GET /enumerations/time_entry_activities.json` | 200，含 `default` 标记 |
| `GET /custom_fields.json` | 200，字段名是 **`is_required`**、**`field_format`**（不是 `required`/`type`），`possible_values` 带 `{value,label}` |
| `GET /queries.json` | 200，只给 `id/name/is_public/project_id`；`POST /queries.json` → 403（不能建已存查询） |
| `GET /roles.json` | 200（管理员）；普通账号 403，用 `/projects/:id/memberships.json` 降级 |
| `GET /workflows.json` | **403**：该路由只认管理员网页 session，API Key 拿不到完整「角色×跟踪器×状态」矩阵 |
| `GET /settings.json` | 403（含 API 开关状态，只能人工在网页端确认） |
| `include=allowed_statuses` | 单条 issue 可拿到「当前可去的状态」，是工作流唯一可用来源 |

结论：**完整工作流矩阵无法通过 REST 获取**。`rmx` 改为观测式记录（每次流转把 `allowed_statuses` 归档），
实现见 `references/instance-rules.md` 的工作流小节；建单/改状态前应先看已观测到的路径，不要假设任意两状态互通。

## 6.x 相对 5.x 的变更

- journal 响应新增 `updated_on` / `updated_by`
- `/users.json` 响应新增 `status`；user 响应新增 `auth_source`
- **默认角色 User visibility 从 "all" 收紧为 "members of visible projects"** → 成员/用户名解析可能比 5.x 少，姓名缺失显示 `#<id>`
- 6.0 移除 Redcarpet Markdown，全面转 CommonMark
- 6.0.0/6.0.1 已知回归：hours 返回 Rational 分数串（#41819）、projects 分页失效（#41791），6.0.2 修复——CLI 两边都兼容
- 推断项（实现时探活）：`closed_on` 过滤器（周报口径依赖）；不支持则回退解析 journals

## 错误处理

| 状态 | 含义 | 处置 |
|---|---|---|
| 401 | key 无效/过期 | `config test`，重新 init |
| 403 | 权限不足 | 找功能等价的非管理员端点（memberships） |
| 404 | 不存在或无权 | 核对 id 与项目权限 |
| 406 | REST API 未启用 | 管理员勾选启用 |
| 412 | Switch-User 目标无效 | 核对 login，确认账号激活 |
| 422 | 校验失败 | `errors` 数组透传 |
