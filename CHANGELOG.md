# CHANGELOG

> 本文件由 AI 生成，需人工审核。v1.6.0 的改动均为 AI 完成，逐项列出以便复核。

## 1.6.0 — 2026-12-09（AI 优化：文档瘦身 + 输出精简 + 命名统一）

**文档层（省常驻与触发 token）**
- `SKILL.md`：184 → 72 行；frontmatter 三份同义 description 合并为 1 条（700+ → 84 字）；删除与 `references/cli-recipes.md` 重复的命令速查；mTLS/Key/证书细节外置到 references。
- `references/cli-recipes.md`：146 → 78 行，删除与 SKILL.md 重复的单条速查，补 `--fields/--compact/--brief` 与版本过滤。
- `references/report-templates.md`、`credential-security.md`、`ca-and-tls.md`：加“按需加载”标注。
- `INSTALL.md`：103 → 66 行；宿主探测改为 `~/.claude` 优先并支持 `REDMINE_SKILLS_DIR`。
- `_meta.json`：版本 1.6.0。

**子技能（重名修正 + 瘦身）**
- `redmine-pm-product` → `redmine-product`、`redmine-pm-project` → `redmine-project`、`redmine-dept-head` → `redmine-dept`，与目录名一致；互相引用改新名，删掉写死的 `automation-task-manager`/`CODEBUDDY_SESSION_TYPE`。
- 5 个子技能 280 → ~200 行，样板说明统一回父技能。

**运行输出（省实际调用 token）**
- `scripts/lib/output.py`：新增 `restrict_fields` / `truncate_descriptions` / `brief_issue`，`emit_ok` 支持 `compact`、`quiet`。
- `scripts/rmx.py`：新增全局参数 `--compact --fields --brief --max-desc --quiet --timeout`；`issue list` JSON 默认只回摘要字段（`--full` 回原样）；`issue show --brief` 摘要+最近 3 条评论；`--json` 保留兼容；`issue list` 新增 `--fixed-version`。
- 实测（真实服务、10 条）：`issue list` 13,269 → 3,547 字节（-73%），`--compact` 2,610（-80%），`--md` 1,000（-92%）；`issue show` 2,625 → `--brief` 458 字节（-83%）。

**易用性与速度**
- 新增 `scripts/rmx`、`scripts/rmx.cmd` 短入口；新增 `rmx start`（配置+连通+偏好+下一步）。
- `scripts/lib/client.py` 支持 `--timeout` 覆盖；默认行为不变。
- `rmx.py` 文件头加章节索引，未拆包（import 开销可忽略，避免回归）。

**未改动（安全红线原样）**：API Key 只走 stdin/header、写操作三态门禁、审计落盘、mTLS 转换逻辑、凭据保险箱。

**待人工确认**
1. `issue list` JSON 默认字段变少（如需旧结构加 `--full`），请确认下游脚本无硬依赖。
2. 子技能改名后旧触发名失效，若有外部引用请同步。
