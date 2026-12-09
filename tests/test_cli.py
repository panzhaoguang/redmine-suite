# -*- coding: utf-8 -*-
"""端到端测试：起 mock Redmine，跑 rmx CLI，断言契约与业务正确性。

运行: python3 tests/test_cli.py   （或 python3 -m pytest tests/test_cli.py -v）
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RMX = str(ROOT / "scripts" / "rmx.py")
MOCK = str(ROOT / "scripts" / "mock" / "mock_server.py")
PORT = 8989
BASE = f"http://127.0.0.1:{PORT}"

sys.path.insert(0, str(ROOT / "scripts"))
from lib import num  # noqa: E402


def run_rmx(args, env_extra=None, stdin=None):
    env = dict(os.environ)
    env["REDMINE_SUITE_HOME"] = tempfile.mkdtemp(prefix="rmx-test-")
    env.pop("REDMINE_URL", None)
    env.pop("REDMINE_API_KEY", None)
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([sys.executable, RMX] + args, capture_output=True,
                       text=True, env=env, input=stdin, timeout=60)
    return p


def parse_out(p):
    """rmx 成功输出是 JSON 契约。"""
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"输出不是合法 JSON:\n{p.stdout}\nstderr: {p.stderr}")


class TestNum(unittest.TestCase):
    """hours 三种形态解析。"""

    def test_rational_strings(self):
        self.assertEqual(num.parse_hours("8/1"), 8.0)
        self.assertEqual(num.parse_hours("1/4"), 0.25)
        self.assertEqual(num.parse_hours("4/2"), 2.0)

    def test_float_and_str(self):
        self.assertEqual(num.parse_hours(0.25), 0.25)
        self.assertEqual(num.parse_hours("1.5"), 1.5)
        self.assertEqual(num.parse_hours("0.25"), 0.25)
        self.assertIsNone(num.parse_hours(None))
        self.assertIsNone(num.parse_hours(""))
        self.assertIsNone(num.parse_hours("abc"))

    def test_sum(self):
        self.assertEqual(num.sum_hours(["8/1", 0.25, "1.5", None, "bad"]), 9.75)


class TestEndToEnd(unittest.TestCase):
    proc = None

    @classmethod
    def setUpClass(cls):
        import urllib.request
        (ROOT / "scripts" / "mock" / "_mock_state.json").unlink(missing_ok=True)
        cls.proc = subprocess.Popen([sys.executable, MOCK, str(PORT)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(30):
            try:
                urllib.request.urlopen(BASE + "/", timeout=1)
                return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("mock server 启动失败")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=5)

    ENV = {"REDMINE_URL": BASE, "REDMINE_API_KEY": "a" * 40}

    # ------------------------------------------------------------ config

    def test_config_init_via_stdin(self):
        p = run_rmx(["config", "init", "--url", BASE, "--api-key-stdin"],
                    stdin="b" * 40 + "\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(p)
        self.assertTrue(out["data"]["credential_backend"] in ("dpapi", "keychain", "file"))
        # config show 脱敏
        p = run_rmx(["config", "show"], env_extra={"REDMINE_URL": BASE, "REDMINE_API_KEY": "b" * 40})
        out = parse_out(p)
        self.assertEqual(out["data"]["api_key"], "***bbbb")
        self.assertNotIn("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", json.dumps(out))

    def test_no_key_usage_error(self):
        p = run_rmx(["me"])
        self.assertEqual(p.returncode, 3)
        out = json.loads(p.stderr)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "CONFIG_INCOMPLETE")

    # ------------------------------------------------------------ doctor

    def test_doctor_full(self):
        p = run_rmx(["doctor"], env_extra=self.ENV)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(p)
        checks = {c["name"]: c["status"] for c in out["data"]["checks"]}
        self.assertEqual(checks.get("credential"), "pass")
        self.assertEqual(checks.get("dns"), "pass")
        self.assertEqual(checks.get("auth"), "pass")
        self.assertEqual(checks.get("permission"), "warn")   # mock 非管理员
        self.assertEqual(checks.get("version"), "pass")      # footer 回退探测 6.0.5
        self.assertIn(checks.get("tls_verify", "pass"), ("pass",))
        # doctor 整体 exit 0
        self.assertEqual(out["data"]["summary"]["fail"], 0)

    # ------------------------------------------------------------ me / project

    def test_me(self):
        p = run_rmx(["me"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["data"]["login"], "panzh")
        self.assertFalse(out["data"]["admin"])

    def test_project_list(self):
        p = run_rmx(["project", "list", "--json"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["meta"]["total"], 2)
        self.assertEqual(len(out["data"]), 2)

    def test_project_members_degraded(self):
        p = run_rmx(["project", "members", "1", "--with-users"], env_extra=self.ENV)
        out = parse_out(p)
        names = [r["name"] for r in out["data"]]
        self.assertIn("成员0号", names)
        self.assertIn("前端组", names)  # group 类型的 membership 也能列出
        self.assertTrue(any("memberships.json" in w for w in out["meta"].get("warnings", [])))

    def test_project_versions_rational(self):
        p = run_rmx(["project", "versions", "1"], env_extra=self.ENV)
        out = parse_out(p)
        v1 = out["data"][0]
        self.assertEqual(v1["estimated_hours"], 120.0)  # "120/1" -> 120.0
        self.assertEqual(v1["spent_hours"], 45.0)

    # ------------------------------------------------------------ issue list

    def test_issue_list_paging(self):
        p = run_rmx(["issue", "list", "--all", "--json"], env_extra=self.ENV)
        out = parse_out(p)
        # mock: 250 条中 open 状态占 3/5 * 250 = 150
        self.assertEqual(out["meta"]["returned"], out["meta"]["total"])
        self.assertGreater(out["meta"]["returned"], 100)  # 确实翻页了

    def test_issue_list_default_open_only(self):
        p = run_rmx(["issue", "list", "--json", "--full"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertLessEqual(len(out["data"]), 25)  # 默认 limit 25
        for i in out["data"]:
            self.assertNotIn(i["status"]["id"], (5, 6))  # mock: id%5==4 -> Closed

    def test_issue_list_me(self):
        p = run_rmx(["issue", "list", "--assigned", "me", "--json", "--full"],
                    env_extra=self.ENV)
        out = parse_out(p)
        # mock: me -> user id 10（current user）
        self.assertGreater(out["meta"]["total"], 0)
        for i in out["data"]:
            self.assertEqual(i["assigned_to"]["id"], 10)

    def test_issue_list_default_is_summary(self):
        """默认 JSON 只回摘要字段（省 token），不返回 description/journals。"""
        p = run_rmx(["issue", "list", "--json"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertGreater(len(out["data"]), 0)
        i = out["data"][0]
        self.assertIn("subject", i)
        self.assertNotIn("description", i)
        self.assertIsInstance(i["status"], str)

    def test_issue_list_fields_projection(self):
        p = run_rmx(["issue", "list", "--fields", "id,subject", "--compact"],
                    env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(set(out["data"][0].keys()), {"id", "subject"})
        self.assertNotIn("\n  ", p.stdout.strip())

    def test_issue_show_brief_truncates(self):
        p = run_rmx(["issue", "show", "100", "--brief"], env_extra=self.ENV)
        out = parse_out(p)
        d = out["data"]
        self.assertEqual(d["id"], 100)
        self.assertLessEqual(len(d["journals_last"]), 3)
        self.assertLessEqual(len(d["description"]), 400)

    def test_issue_show_max_desc(self):
        p = run_rmx(["issue", "show", "100", "--max-desc", "2"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertIn("已截断", out["data"]["description"])

    def test_issue_show_full_keeps_description(self):
        p = run_rmx(["issue", "show", "100", "--max-desc", "2", "--full"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertNotIn("已截断", out["data"]["description"])

    def test_issue_show_md(self):
        p = run_rmx(["issue", "show", "100", "--md"], env_extra=self.ENV)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.lstrip().startswith("## #100 "), p.stdout[:80])
        self.assertIn("状态：", p.stdout)

    def test_truncation_not_applied_to_dry_run_payload(self):
        """dry-run 预览必须与实际写入一致：描述不被默认截断。"""
        long_desc = "需求描述" * 300
        p = run_rmx(["issue", "create", "--project", "1", "--subject", "x",
                     "--desc", long_desc, "--dry-run"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["data"]["payload"]["issue"]["description"], long_desc)

    def test_quiet_keeps_warnings(self):
        base = run_rmx(["project", "members", "1", "--with-users"], env_extra=self.ENV)
        self.assertTrue(parse_out(base)["meta"].get("warnings"))
        p = run_rmx(["project", "members", "1", "--with-users", "--quiet"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertNotIn("total", out["meta"])
        self.assertTrue(out["meta"].get("warnings"))

    def test_quiet_no_meta_without_warnings(self):
        p = run_rmx(["issue", "list", "--quiet"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(set(out.keys()), {"ok", "data"})

    def test_issue_list_date_filter_urlencoded(self):
        p = run_rmx(["issue", "list", "--updated-since", "2026-11-01", "--json"],
                    env_extra=self.ENV)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(p)
        self.assertTrue(out["ok"])

    def test_issue_show_journals(self):
        p = run_rmx(["issue", "show", "100", "--include", "journals,children"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["data"]["id"], 100)
        self.assertIn("journals", out["data"])
        # 6.0 journal 新增字段
        self.assertIn("updated_by", out["data"]["journals"][0])

    # ------------------------------------------------------------ issue write

    def test_issue_create_dry_run(self):
        p = run_rmx(["issue", "create", "--project", "1", "--subject", "测试需求",
                     "--dry-run"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertTrue(out["data"]["dry_run"])
        self.assertEqual(out["data"]["payload"]["issue"]["subject"], "测试需求")

    def test_issue_create_non_tty_requires_yes(self):
        p = run_rmx(["issue", "create", "--project", "1", "--subject", "测试需求"],
                    env_extra=self.ENV)
        self.assertEqual(p.returncode, 10)
        err = json.loads(p.stderr)
        self.assertEqual(err["error"]["code"], "CONFIRM_REQUIRED")

    def test_issue_create_with_yes(self):
        p = run_rmx(["issue", "create", "--project", "1", "--subject", "确认建单",
                     "--yes"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["data"]["id"], 9001)  # mock 计数从 9001 开始

    def test_issue_create_422(self):
        # mock: POST /issues.json 空 subject -> 422（--yes 跳过确认）
        # 但 CLI 层 --subject 必填，所以构造空 subject 走 stderr 校验；此处用 update 422
        p = run_rmx(["issue", "update", "4999", "--progress", "50", "--yes"],
                    env_extra=self.ENV)
        self.assertEqual(p.returncode, 6)
        err = json.loads(p.stderr)
        self.assertEqual(err["error"]["code"], "VALIDATION_FAILED")
        self.assertIn("Start date must be before due date", err["error"]["errors"])

    def test_issue_transition_allowed_statuses(self):
        # mock: issue 100 allowed = [In Progress(2), Resolved(3), Closed(5)]
        p = run_rmx(["issue", "transition", "100", "--to", "In Progress", "--yes"],
                    env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["data"]["to"], "In Progress")

    def test_issue_transition_rejects_illegal(self):
        p = run_rmx(["issue", "transition", "100", "--to", "Fake Status", "--yes"],
                    env_extra=self.ENV)
        self.assertEqual(p.returncode, 6)
        err = json.loads(p.stderr)
        self.assertEqual(err["error"]["code"], "TRANSITION_NOT_ALLOWED")

    def test_issue_bulk_update_partial_failure(self):
        # mock: PUT 4999 -> 422；其余成功
        p = run_rmx(["issue", "bulk-update", "--ids", "1,2,4999", "--progress", "30",
                     "--yes", "--confirm-batch"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["data"]["requested"], 3)
        self.assertEqual(out["data"]["succeeded"], 2)
        self.assertEqual(out["data"]["failed"], 1)

    def test_issue_bulk_requires_confirm_batch(self):
        p = run_rmx(["issue", "bulk-update", "--ids", "1,2,3,4,5,6", "--progress", "30",
                     "--yes"], env_extra=self.ENV)
        self.assertEqual(p.returncode, 10)
        err = json.loads(p.stderr)
        self.assertEqual(err["error"]["code"], "CONFIRM_BATCH_REQUIRED")

    # ------------------------------------------------------------ time

    def test_time_entries_mixed_hours(self):
        p = run_rmx(["time", "list", "--json"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["meta"]["total"], 4)
        hours = [num.parse_hours(e["hours"]) for e in out["data"]]
        self.assertEqual(hours, [8.0, 0.25, 1.5, 2.0])  # "8/1", 0.25, "1.5", "4/2"

    # ------------------------------------------------------------ 安全

    def test_key_never_leaks_in_output(self):
        key = "f" * 40
        p = run_rmx(["config", "show"], env_extra={"REDMINE_URL": BASE, "REDMINE_API_KEY": key})
        combined = p.stdout + p.stderr
        self.assertNotIn(key, combined)
        self.assertIn("***", combined)


    # ------------------------------------------------------------ M2: import/tree/followup

    def test_issue_import_dry_run(self):
        plan = ROOT / "tests" / "fixtures" / "import_plan.md"
        plan.parent.mkdir(exist_ok=True)
        plan.write_text("## 需求A\n\n描述文字。\n\n- 子任务A1\n- 子任务A2\n"
                        "## 需求B\n- 子任务B1\n", encoding="utf-8")
        p = run_rmx(["issue", "import", "--file", str(plan), "--project", "1",
                     "--dry-run"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertTrue(out["data"]["dry_run"])
        # 需求A(1父+2子) + 需求B(1父+1子) = 5
        self.assertEqual(out["data"]["total_planned"], 5)
        self.assertEqual(len(out["data"]["results"]), 5)

    def test_issue_import_real_and_resume(self):
        plan = ROOT / "tests" / "fixtures" / "import_plan2.md"
        plan.write_text("## 需求X\n- 子任务X1\n", encoding="utf-8")
        env = dict(self.ENV)
        env["REDMINE_SUITE_HOME"] = tempfile.mkdtemp(prefix="rmx-import-")
        p = run_rmx(["issue", "import", "--file", str(plan), "--project", "1",
                     "--yes", "--confirm-batch"], env_extra=env)
        out = parse_out(p)
        self.assertEqual(out["data"]["created"], 2)
        # resume：全部跳过
        p = run_rmx(["issue", "import", "--file", str(plan), "--project", "1",
                     "--yes", "--confirm-batch", "--resume"], env_extra=env)
        out = parse_out(p)
        self.assertEqual(out["data"]["created"], 0)
        self.assertEqual(out["data"]["skipped"], 2)

    def test_issue_tree_md(self):
        p = run_rmx(["issue", "tree", "--project", "1", "--md"], env_extra=self.ENV)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("任务树", p.stdout)
        self.assertIn("#1", p.stdout)

    def test_issue_followup_md(self):
        p = run_rmx(["issue", "followup", "--project", "1", "--md"], env_extra=self.ENV)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("跟进清单", p.stdout)
        self.assertIn("未指派", p.stdout)
        p = run_rmx(["issue", "followup", "--project", "1"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["data"]["scanned_open"], 150)
        self.assertGreater(len(out["data"]["unassigned"]), 0)

    def test_issue_subtask_non_tty_requires_yes(self):
        p = run_rmx(["issue", "subtask", "--parent", "1", "--subject", "子任务"],
                    env_extra=self.ENV)
        self.assertEqual(p.returncode, 10)


    # ------------------------------------------------------------ M3/M4

    def test_member_load(self):
        p = run_rmx(["project", "load", "1", "--md"], env_extra=self.ENV)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("成员负载", p.stdout)
        p = run_rmx(["project", "load", "1"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertGreater(len(out["data"]), 0)
        self.assertTrue(any(w.startswith("覆盖口径") for w in out["meta"].get("warnings", [])))

    def test_report_product_matrix(self):
        p = run_rmx(["report", "product", "--project", "1"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertGreater(out["data"]["total"], 0)
        self.assertTrue(out["data"]["matrix"])

    def test_report_dept_multi(self):
        p = run_rmx(["report", "dept", "--projects", "1,2", "--md"], env_extra=self.ENV)
        self.assertIn("部门跨项目汇总", p.stdout)
        self.assertIn("合计", p.stdout)

    def test_report_dev(self):
        p = run_rmx(["report", "dev"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertIn("my_open", out["data"])
        self.assertIn("week_hours", out["data"])

    def test_time_summary_by_user(self):
        p = run_rmx(["time", "summary", "--by", "user"], env_extra=self.ENV)
        out = parse_out(p)
        # mock 4 条: 成员0号 8+1.5=9.5, 成员1号 0.25+2=2.25
        total = [d for d in out["data"] if d["group"] == "TOTAL"][0]
        self.assertEqual(total["hours"], 11.75)

    def test_digest_daily_cached_and_force(self):
        # 同一 REDMINE_SUITE_HOME 内跑两次，第二次应命中缓存
        env = {"REDMINE_URL": BASE, "REDMINE_API_KEY": "a" * 40}
        home = tempfile.mkdtemp(prefix="rmx-digest-")
        env["REDMINE_SUITE_HOME"] = home
        p = run_rmx(["digest", "daily", "--md"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Redmine 日报", p.stdout)
        p2 = run_rmx(["digest", "daily", "--md"], env_extra=env)
        self.assertIn("Redmine 日报", p2.stdout)
        import json as _json
        out2 = _json.loads(p2.stdout) if p2.stdout.strip().startswith("{") else None
        # --md 模式 stdout 是 Markdown；缓存标志在 meta 由 stderr 提示
        self.assertIn("缓存", p2.stderr)

    def test_digest_overdue(self):
        p = run_rmx(["digest", "overdue", "--md"], env_extra=self.ENV)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("超期预警", p.stdout)

    # ------------------------------------------------------ setup / prefs / config update

    def _persist_env(self):
        """prefs/凭据测试用共享 REDMINE_SUITE_HOME（跨多次 run_rmx 持久）。"""
        if not hasattr(self, "_persist_home"):
            self._persist_home = tempfile.mkdtemp(prefix="rmx-persist-")
        return {**self.ENV, "REDMINE_SUITE_HOME": self._persist_home}

    def test_setup_needs_config_without_env(self):
        env = {"REDMINE_SUITE_HOME": tempfile.mkdtemp()}  # 不带 URL/KEY
        p = run_rmx(["setup"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(p)
        self.assertEqual(out["data"]["status"], "needs_config")
        guide = out["data"]["agent_guide"]
        fields = {f["field"] for f in guide["collect"]}
        # v1.5.0：首次配置收成「地址 / Key / p12 路径」三项，
        # mTLS 客户端证书改由一条 mtls 命令完成，不再要求 AI 收集 CA 或 PEM 路径。
        self.assertEqual(fields, {"url", "api_key", "p12"})
        self.assertIn("--api-key-stdin", guide["write_cmd"])
        self.assertIn("mtls", guide["mtls_cmd"])
        self.assertIn("Ctrl+V", guide["key_hint"])

    def test_setup_already_configured(self):
        p = run_rmx(["setup"], env_extra=self.ENV)
        out = parse_out(p)
        self.assertEqual(out["data"]["status"], "already_configured")

    def test_prefs_alias_and_project_resolution(self):
        env = self._persist_env()
        run_rmx(["prefs", "alias", "add", "别名A", "1"], env_extra=env)
        p = run_rmx(["issue", "list", "--project", "别名A", "--limit", "1"], env_extra=env)
        out = parse_out(p)
        self.assertTrue(out["ok"])
        # mock 的 /projects.json 数据 id=1，按名称在线解析
        p2 = run_rmx(["issue", "list", "--project", "VPP DR 平台", "--limit", "1"], env_extra=env)
        self.assertTrue(parse_out(p2)["ok"], p2.stderr)

    def test_prefs_shortcut_and_run(self):
        env = self._persist_env()
        run_rmx(["prefs", "shortcut", "add", "t1", "issue list --project 1 --limit 3"],
                env_extra=env)
        p = run_rmx(["run", "t1"], env_extra=env)
        out = parse_out(p)
        self.assertTrue(out["ok"])
        self.assertLessEqual(len(out["data"]), 3)
        # 全局参数透传：--md 从外层传入嵌套命令
        p2 = run_rmx(["run", "t1", "--", "--md"], env_extra=env)
        self.assertIn("|", p2.stdout)

    def test_prefs_show_and_stale(self):
        env = self._persist_env()
        run_rmx(["prefs", "set", "--default-project", "1", "--time-activity", "9"],
                env_extra=env)
        run_rmx(["prefs", "refresh"], env_extra=env)
        p = run_rmx(["prefs", "show"], env_extra=env)
        out = parse_out(p)["data"]
        self.assertEqual(out["default_project"], "1")
        self.assertEqual(out["defaults"]["time_activity_id"], 9)
        self.assertGreaterEqual(out["cached_projects"], 1)
        self.assertEqual(out["stale_days"], 0)

    def test_prefs_clear_requires_confirm(self):
        env = self._persist_env()
        run_rmx(["prefs", "set", "--default-project", "1"], env_extra=env)
        p = run_rmx(["prefs", "clear"], env_extra=env)
        self.assertEqual(p.returncode, 10)
        p2 = run_rmx(["prefs", "clear", "--yes"], env_extra=env)
        self.assertEqual(parse_out(p2)["data"]["cleared"], True)

    def test_config_update_key_and_ca(self):
        # 不带 REDMINE_API_KEY 环境变量，验证保险箱层写入
        env = {k: v for k, v in self._persist_env().items() if k != "REDMINE_API_KEY"}
        p = run_rmx(["config", "update", "--api-key-stdin"], env_extra=env, stdin="b" * 40)
        out = parse_out(p)
        self.assertTrue(out["data"]["changed"]["api_key"].startswith("***"))
        self.assertTrue(out["data"]["verified"])
        p2 = run_rmx(["config", "update", "--ca-bundle", "/nope.pem"], env_extra=env)
        self.assertNotEqual(p2.returncode, 0)
        self.assertFalse(json.loads(p2.stderr)["ok"])  # 错误走 stderr

    def test_mtls_client_cert_config_layers(self):
        # 客户端证书：config.json 层 + 环境变量层 + validate 检查（需持久 home）
        env = self._persist_env()
        p = run_rmx(["config", "update", "--client-cert", "/nope/client.pem"],
                    env_extra=env)
        self.assertNotEqual(p.returncode, 0)  # 文件不存在应报错
        import os as _os, tempfile as _tf
        pem = _os.path.join(_tf.mkdtemp(), "client.pem")
        open(pem, "w").write("dummy")
        p = run_rmx(["config", "update", "--client-cert", pem], env_extra=env)
        out = parse_out(p)
        self.assertEqual(out["data"]["changed"]["client_cert"], pem)
        # show 显示、密码打码
        out = parse_out(run_rmx(["config", "show"], env_extra=env))["data"]
        self.assertEqual(out["client_cert"], pem)
        self.assertIsNone(out["client_cert_password"])
        # 环境变量层覆盖
        env2 = dict(env)
        env2["REDMINE_CLIENT_CERT"] = "/env/override.pem"
        out = parse_out(run_rmx(["config", "show", "--show-source"], env_extra=env2))["data"]
        self.assertEqual(out["client_cert"], "/env/override.pem")
        self.assertEqual(out["sources"]["client_cert"], "env")
        # 清除
        p = run_rmx(["config", "update", "--client-cert-clear"], env_extra=env)
        out = parse_out(p)
        self.assertIsNone(out["data"]["changed"]["client_cert"])

    def test_mtls_doctor_client_cert_warn(self):
        # 未配置客户端证书：doctor 应为 warn 而非 fail（单向 TLS 站点可忽略）
        out = parse_out(run_rmx(["doctor"], env_extra=self.ENV))["data"]
        checks = {c["name"]: c["status"] for c in out["checks"]}
        self.assertEqual(checks["client_cert"], "warn")

    # ------------------------------------------------------ 快速单查单改（不依赖角色）

    def test_time_update_full_flow(self):
        # dry-run：带原值对比
        p = run_rmx(["time", "update", "2", "--hours", "6", "--comment", "修正",
                     "--dry-run"], env_extra=self.ENV)
        out = parse_out(p)["data"]
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["payload"]["time_entry"]["hours"], 6.0)
        self.assertEqual(out["current"]["hours"], 0.25)  # mock 原值
        # 真改
        p2 = run_rmx(["time", "update", "2", "--hours", "6", "--comment", "修正", "--yes"],
                     env_extra=self.ENV)
        out2 = parse_out(p2)["data"]
        self.assertEqual(out2["id"], 2)
        self.assertEqual(out2["updated"]["hours"], 6.0)
        # 不存在的条目 → 404
        p3 = run_rmx(["time", "update", "99", "--hours", "6", "--yes"], env_extra=self.ENV)
        self.assertNotEqual(p3.returncode, 0)
        # 无字段 → 用法错误
        p4 = run_rmx(["time", "update", "2"], env_extra=self.ENV)
        self.assertEqual(p4.returncode, 2)
        # 非 TTY 且无 --yes → 确认门禁（退出码 10）
        p5 = run_rmx(["time", "update", "2", "--hours", "6"], env_extra=self.ENV)
        self.assertEqual(p5.returncode, 10)

    def test_project_update_full_flow(self):
        p = run_rmx(["project", "update", "1", "--name", "新名字", "--dry-run"],
                    env_extra=self.ENV)
        out = parse_out(p)["data"]
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["current"]["name"], "VPP DR 平台")
        self.assertEqual(out["payload"]["project"]["name"], "新名字")
        p2 = run_rmx(["project", "update", "1", "--name", "新名字", "--yes"],
                     env_extra=self.ENV)
        self.assertTrue(parse_out(p2)["data"]["updated"]["name"] == "新名字")
        # desc-only 更新（未传 name）应成功：Redmine PUT 只改传入字段
        p3 = run_rmx(["project", "update", "1", "--desc", "x", "--yes"], env_extra=self.ENV)
        self.assertEqual(p3.returncode, 0, p3.stderr)
        self.assertTrue(parse_out(p3)["ok"])
        # 404：不存在项目
        p4 = run_rmx(["project", "update", "99", "--name", "x", "--yes"], env_extra=self.ENV)
        self.assertNotEqual(p4.returncode, 0)
        # 确认门禁
        p5 = run_rmx(["project", "update", "1", "--name", "y"], env_extra=self.ENV)
        self.assertEqual(p5.returncode, 10)

    def test_config_show_masks_new_key(self):
        env = {k: v for k, v in self._persist_env().items() if k != "REDMINE_API_KEY"}
        run_rmx(["config", "update", "--api-key-stdin"], env_extra=env, stdin="b" * 40)
        p = run_rmx(["config", "show"], env_extra=env)
        out = parse_out(p)
        self.assertEqual(out["data"]["api_key"], "***" + ("b" * 40)[-4:])
        self.assertNotIn("bbbbbbbb", json.dumps(out))


if __name__ == "__main__":
    unittest.main(verbosity=2)
