# -*- coding: utf-8 -*-
"""端到端测试：起 mock Redmine，跑 rmx CLI，断言契约与业务正确性。

覆盖范围＝技能保留的核心操作面：
config / cert / mtls / setup / doctor / me / project(list,show) /
issue(list,show,create,update,transition) / time(list,log) / meta / raw

运行: python3 tests/test_cli.py   （或 python3 -m pytest tests/test_cli.py -v）
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]   # dev/tests/ -> 仓库根
RMX = str(ROOT / "scripts" / "rmx.py")
MOCK = str(ROOT / "dev" / "mock" / "mock_server.py")
PORT = 8989
BASE = f"http://127.0.0.1:{PORT}"

sys.path.insert(0, str(ROOT / "scripts"))
from lib import num  # noqa: E402


def site_dir(home):
    """企业目录：URL 决定 slug（测试里就是 127-0-0-1-8989）。"""
    slug = "".join(ch if ch.isalnum() else "-" for ch in BASE.split("://", 1)[-1].rstrip("/"))
    while "--" in slug:
        slug = slug.replace("--", "-")
    return Path(home) / "sites" / slug.strip("-")


def udir(home, *parts, profile="default"):
    """某用户目录：<home>/sites/<企业>/users/<profile>/<parts>。"""
    base = site_dir(home) / "users" / profile
    return base / Path(*parts) if parts else base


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


def parse_err(p):
    """失败时错误 JSON 走 stderr（stdout 只放成功结果）。"""
    for raw in (p.stdout, p.stderr):
        raw = (raw or "").strip()
        if raw.startswith("{"):
            return json.loads(raw)
    try:
        return json.loads((p.stderr or p.stdout).strip())
    except json.JSONDecodeError:
        raise AssertionError(f"输出不是合法 JSON:\nstdout={p.stdout}\nstderr={p.stderr}")


def online(**extra):
    env = {"REDMINE_URL": BASE, "REDMINE_API_KEY": "test-key"}
    env.update(extra)
    return env


class TestInstanceRules(unittest.TestCase):
    """企业必填规则：本地预校验，避免把注定 422 的请求发出去。"""

    def test_no_rules_file_means_no_check(self):
        p = run_rmx(["rules", "show", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(parse_out(p)["data"]["configured"])

    def test_init_writes_rules(self):
        home = tempfile.mkdtemp(prefix="rmx-rules-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        out = parse_out(run_rmx(["rules", "init", "--json"], env_extra=env))["data"]
        self.assertTrue(out["written"])
        self.assertIn("custom_field:2", out["rules"]["transitions"]["已排期"]["require"])
        self.assertEqual(out["rules"]["time_log"]["require"], ["issue", "activity", "comment"])
        again = parse_out(run_rmx(["rules", "init", "--json"], env_extra=env))
        self.assertFalse(again["data"]["written"])
        self.assertTrue(again["meta"]["warnings"])

    def test_time_log_requires_comment_when_rules_present(self):
        home = tempfile.mkdtemp(prefix="rmx-rules2-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--json"], env_extra=env)
        p = run_rmx(["time", "log", "--issue", "1", "--hours", "2", "--dry-run", "--json"],
                    env_extra=env)
        self.assertEqual(p.returncode, 6, p.stderr)
        self.assertEqual(parse_err(p)["error"]["code"], "RULE_VIOLATION")
        ok = run_rmx(["time", "log", "--issue", "1", "--hours", "2", "--activity", "开发",
                      "--comment", "联调", "--dry-run", "--json"], env_extra=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_time_log_requires_activity(self):
        """本实例活动必填：缺 --activity 在本地就被拦。"""
        home = tempfile.mkdtemp(prefix="rmx-rules4-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--json"], env_extra=env)
        p = run_rmx(["time", "log", "--issue", "1", "--hours", "2",
                     "--comment", "联调", "--dry-run", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 6, p.stderr)
        self.assertIn("活动", parse_err(p)["error"]["message"])
        ok = run_rmx(["time", "log", "--issue", "1", "--hours", "2", "--activity", "开发",
                      "--comment", "联调", "--dry-run", "--json"], env_extra=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_daily_limit_warning_not_blocking(self):
        """超过单日上限只提醒不阻断：mock 里 me(10) 当天已有 8h + 1.5h。"""
        home = tempfile.mkdtemp(prefix="rmx-rules5-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--json"], env_extra=env)
        p = run_rmx(["time", "log", "--issue", "1", "--hours", "3", "--activity", "开发",
                     "--comment", "加班", "--dry-run", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        warns = parse_out(p)["meta"].get("warnings") or []
        self.assertTrue(any("单日上限" in w for w in warns), warns)

    def test_dedupe_ignores_same_activity_different_comment(self):
        """备注可以不同：同活动同工时但备注不同，不算重复。"""
        # mock 静态数据里 issue 1 / me / 8h / 开发 / 备注空
        hit = run_rmx(["time", "log", "--issue", "1", "--hours", "8", "--activity", "开发",
                       "--dedupe", "--yes", "--json"], env_extra=online())
        self.assertEqual(hit.returncode, 0, hit.stderr)
        self.assertTrue(parse_out(hit)["data"].get("skipped"), "完全一致应判重")
        miss = run_rmx(["time", "log", "--issue", "1", "--hours", "8", "--activity", "开发",
                        "--comment", "另一件事", "--dedupe", "--yes", "--json"], env_extra=online())
        self.assertFalse(parse_out(miss)["data"].get("skipped"), "备注不同不应判重")

    def test_workflow_snapshot_recorded(self):
        """流转前的 allowed_statuses 会落成本地流转图。"""
        home = tempfile.mkdtemp(prefix="rmx-wf-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        # 用 update --status 触发（不改规则的话不会拦），先写空规则关闭校验
        site_dir(home).mkdir(parents=True, exist_ok=True)
        (site_dir(home) / "rules.json").write_text('{"version":1}', encoding="utf-8")
        run_rmx(["issue", "transition", "1", "--to", "2", "--dry-run", "--json"], env_extra=env)
        out = parse_out(run_rmx(["meta", "workflow", "--json"], env_extra=env))["data"]
        self.assertTrue(out["edges"], "应记录到至少一条流转边")
        self.assertIn("file", out)

    def test_transition_scheduled_requires_source(self):
        """改「已排期」(mock 里叫 In Progress) 还要来源(cf 2)：不给就在本地被拦。"""
        home = tempfile.mkdtemp(prefix="rmx-rules6-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--offline", "--json"], env_extra=env)
        site_dir(home).mkdir(parents=True, exist_ok=True)
        rp = site_dir(home) / "rules.json"
        raw = json.loads(rp.read_text(encoding="utf-8"))
        raw["transitions"]["In Progress"] = {"require": ["assigned_to", "start_date",
                                                         "due_date", "custom_field:2"]}
        rp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        args = ["issue", "transition", "1", "--to", "2", "--assignee", "2",
                "--start-date", "2026-12-10", "--due-date", "2026-12-20", "--dry-run", "--json"]
        p = run_rmx(args, env_extra=env)
        self.assertEqual(p.returncode, 6, p.stderr)
        self.assertIn("来源", parse_err(p)["error"]["message"])
        ok = run_rmx(args + ["--cf", "2=17"], env_extra=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_tracker_specific_rule_overrides_base(self):
        """按跟踪器细分：Feature 不需要来源，其它跟踪器仍按基础规则。"""
        home = tempfile.mkdtemp(prefix="rmx-tracker-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--offline", "--json"], env_extra=env)
        site_dir(home).mkdir(parents=True, exist_ok=True)
        rp = site_dir(home) / "rules.json"
        raw = json.loads(rp.read_text(encoding="utf-8"))
        raw["transitions"]["In Progress"] = {
            "require": ["assigned_to", "custom_field:2"],
            "trackers": {"Feature": {"require": ["assigned_to"]}},
        }
        rp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        # issue 1 → tracker Feature，只给指派人即可
        ok = run_rmx(["issue", "transition", "1", "--to", "2", "--assignee", "2",
                      "--dry-run", "--json"], env_extra=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        # issue 2 → tracker 需求，仍要来源
        bad = run_rmx(["issue", "transition", "2", "--to", "2", "--assignee", "2",
                       "--dry-run", "--json"], env_extra=env)
        self.assertEqual(bad.returncode, 6, bad.stderr)
        self.assertIn("来源", parse_err(bad)["error"]["message"])
        self.assertIn("In Progress", parse_err(bad)["error"]["message"])

    def test_init_creates_personal_template(self):
        """rules init 顺手建个人层模板，且不覆盖已有内容。"""
        home = tempfile.mkdtemp(prefix="rmx-initp-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        out = parse_out(run_rmx(["rules", "init", "--offline", "--json"], env_extra=env))["data"]
        self.assertTrue(out["personal_written"])
        self.assertTrue(udir(home, "rules.personal.json").is_file())
        pf = udir(home, "rules.personal.json")
        pf.write_text('{"limits": {"daily_hours": 6}}', encoding="utf-8")
        again = parse_out(run_rmx(["rules", "init", "--offline", "--json"], env_extra=env))["data"]
        self.assertFalse(again["personal_written"])
        self.assertIn("daily_hours", pf.read_text(encoding="utf-8"))

    def test_personal_layer_appends_and_overrides(self):
        """个人层：extra_require 追加，limits 覆盖，require 替换。"""
        home = tempfile.mkdtemp(prefix="rmx-personal-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--offline", "--json"], env_extra=env)
        udir(home, "rules.personal.json").write_text(json.dumps({
            "time_log": {"extra_require": ["hours"]},
            "limits": {"daily_hours": 8},
            "transitions": {"进行中": {"require": ["custom_field:2"]}},
        }, ensure_ascii=False), encoding="utf-8")
        from lib import rules as ruleslib
        old_env = os.environ.get("REDMINE_SUITE_HOME")
        os.environ["REDMINE_SUITE_HOME"] = home
        try:
            rl = ruleslib.load()
        finally:
            if old_env is None:
                os.environ.pop("REDMINE_SUITE_HOME", None)
            else:
                os.environ["REDMINE_SUITE_HOME"] = old_env
        self.assertEqual(rl["time_log"]["require"], ["issue", "activity", "comment", "hours"])
        self.assertEqual(ruleslib.daily_limit(rl), 8)
        self.assertIn("进行中", rl["transitions"])
        self.assertTrue(rl["_layers"]["personal"])
        # 个人层写 require 则整段替换
        udir(home, "rules.personal.json").write_text(json.dumps({
            "time_log": {"require": ["issue", "comment"]}}), encoding="utf-8")
        os.environ["REDMINE_SUITE_HOME"] = home
        try:
            rl2 = ruleslib.load()
        finally:
            os.environ.pop("REDMINE_SUITE_HOME", None)
        self.assertEqual(rl2["time_log"]["require"], ["issue", "comment"])

    def test_personal_default_activity_applied(self):
        """个人层 defaults.activity：不写 --activity 就按默认补，并说明来源。"""
        home = tempfile.mkdtemp(prefix="rmx-personal2-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--offline", "--json"], env_extra=env)
        udir(home, "rules.personal.json").write_text(json.dumps({
            "defaults": {"activity": "开发"}}, ensure_ascii=False), encoding="utf-8")
        p = run_rmx(["time", "log", "--issue", "1", "--hours", "2", "--comment", "联调",
                     "--dry-run", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(parse_out(p)["data"]["payload"]["time_entry"]["activity_id"], 9)
        self.assertTrue(any("个人默认" in w for w in parse_out(p)["meta"]["warnings"]))

    def test_profile_reads_cache_and_stale(self):
        """企业信息不另存副本：profile 读的就是 cache 目录；超 7 天标过期。"""
        home = tempfile.mkdtemp(prefix="rmx-profile-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        out = parse_out(run_rmx(["profile", "refresh", "--json"], env_extra=env))["data"]
        self.assertEqual(out["counts"]["custom_field"], 2)
        self.assertEqual([c["name"] for c in out["required_custom_fields"]], ["来源"])
        self.assertFalse(out["stale"])
        self.assertEqual(out["command_ttl_min"], 60)
        self.assertEqual(out["agent_ttl_days"], 7)
        # 数据落在 cache 目录，没有 profile.json 副本
        self.assertFalse((Path(home) / "profile.json").exists())
        cf = next((site_dir(home) / "cache").glob("cache-*-custom_field.json"))
        raw = json.loads(cf.read_text(encoding="utf-8"))
        raw["ts"] = int(time.time()) - 8 * 86400
        cf.write_text(json.dumps(raw), encoding="utf-8")
        stale = parse_out(run_rmx(["profile", "show", "--json"], env_extra=env))["data"]
        self.assertTrue(stale["stale"])

    def test_rules_checked_against_cache(self):
        """规则引用的状态/字段若不存在，rules show 会点名（改名后不静默失效）。"""
        home = tempfile.mkdtemp(prefix="rmx-rulechk-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--offline", "--json"], env_extra=env)
        site_dir(home).mkdir(parents=True, exist_ok=True)
        rp = site_dir(home) / "rules.json"
        raw = json.loads(rp.read_text(encoding="utf-8"))
        raw["transitions"]["不存在的状态"] = {"require": ["custom_field:999"]}
        rp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        out = parse_out(run_rmx(["rules", "show", "--json"], env_extra=env))["data"]
        kinds = {i["kind"] for i in out["rule_issues"]}
        self.assertIn("unknown_status", kinds)
        self.assertIn("unknown_field", kinds)

    def test_as_switch_user_warns_for_non_admin(self):
        """非管理员用 --as 会被服务端忽略，必须明确告警而不是假装成功。"""
        import argparse
        from lib.cli import warn_switch_user

        class FakeClient:
            def whoami(self):
                return {"admin": False}

        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            warn_switch_user(FakeClient(), argparse.Namespace(as_user="zhangsan"))
        self.assertIn("仅管理员", buf.getvalue())
        # 不带 --as 时保持安静
        buf2 = io.StringIO()
        with contextlib.redirect_stderr(buf2):
            warn_switch_user(FakeClient(), argparse.Namespace(as_user=None))
        self.assertEqual(buf2.getvalue(), "")

    def test_audit_log_rotation(self):
        """审计日志超 5MB 自动切成 .1，不丢新记录。"""
        home = tempfile.mkdtemp(prefix="rmx-audit-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["meta", "statuses", "--json"], env_extra=env)
        log_path = udir(home, "audit.log")
        self.assertTrue(log_path.is_file(), "应先写入一份日志")
        # 灌到刚好超过阈值
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("x" * (5 * 1024 * 1024) + "\n")
        run_rmx(["meta", "trackers", "--json"], env_extra=env)
        backup = udir(home, "audit.log.1")
        self.assertTrue(backup.is_file(), "超限后应轮转出 .1")
        self.assertGreater(backup.stat().st_size, 5 * 1024 * 1024)
        self.assertLess(log_path.stat().st_size, 4096, "轮转后新文件应重新开始")
        self.assertIn("trackers", log_path.read_text(encoding="utf-8"))
        self.assertEqual(oct(backup.stat().st_mode)[-3:], "600")

    def test_agent_cache_days_configurable(self):
        """Agent 侧阈值可配：config update --agent-cache-days / --clear 恢复默认。"""
        from lib import resolve as resolvelib
        home = tempfile.mkdtemp(prefix="rmx-attl-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        out = parse_out(run_rmx(["config", "update", "--agent-cache-days", "14",
                                 "--json"], env_extra=env))["data"]
        self.assertEqual(out["changed"]["agent_cache_days"], 14)
        old = os.environ.get("REDMINE_SUITE_HOME")
        os.environ["REDMINE_SUITE_HOME"] = home
        try:
            self.assertEqual(resolvelib.agent_ttl_days(), 14.0)
        finally:
            if old is None:
                os.environ.pop("REDMINE_SUITE_HOME", None)
            else:
                os.environ["REDMINE_SUITE_HOME"] = old
        run_rmx(["config", "update", "--clear-agent-cache-days", "--json"], env_extra=env)
        os.environ["REDMINE_SUITE_HOME"] = home
        try:
            self.assertEqual(resolvelib.agent_ttl_days(), 7)
        finally:
            os.environ.pop("REDMINE_SUITE_HOME", None)
        # rmx 自己的取数阈值不受影响
        self.assertTrue(all(v == 3600 for v in resolvelib.TTLS.values()))

    def test_cache_ttl_uniform(self):
        """所有缓存类型同一套阈值：rmx 1 小时，Agent 7 天。"""
        from lib import resolve as resolvelib
        self.assertTrue(all(v == 3600 for v in resolvelib.TTLS.values()), resolvelib.TTLS)
        self.assertEqual(resolvelib.AGENT_TTL, 7 * 86400)
        self.assertIn("custom_field", resolvelib.KINDS)

    def test_personal_layer_appends_and_overrides(self):
        """个人层：extra_require 追加，limits 覆盖，require 替换。"""
        home = tempfile.mkdtemp(prefix="rmx-personal-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--offline", "--json"], env_extra=env)
        udir(home, "rules.personal.json").write_text(json.dumps({
            "time_log": {"extra_require": ["hours"]},
            "limits": {"daily_hours": 8},
            "transitions": {"进行中": {"require": ["custom_field:2"]}},
        }, ensure_ascii=False), encoding="utf-8")
        from lib import rules as ruleslib
        old_env = os.environ.get("REDMINE_SUITE_HOME")
        os.environ["REDMINE_SUITE_HOME"] = home
        try:
            rl = ruleslib.load()
        finally:
            if old_env is None:
                os.environ.pop("REDMINE_SUITE_HOME", None)
            else:
                os.environ["REDMINE_SUITE_HOME"] = old_env
        self.assertEqual(rl["time_log"]["require"], ["issue", "activity", "comment", "hours"])
        self.assertEqual(ruleslib.daily_limit(rl), 8)
        self.assertIn("进行中", rl["transitions"])
        self.assertTrue(rl["_layers"]["personal"])
        # 个人层写 require 则整段替换
        udir(home, "rules.personal.json").write_text(json.dumps({
            "time_log": {"require": ["issue", "comment"]}}), encoding="utf-8")
        os.environ["REDMINE_SUITE_HOME"] = home
        try:
            rl2 = ruleslib.load()
        finally:
            os.environ.pop("REDMINE_SUITE_HOME", None)
        self.assertEqual(rl2["time_log"]["require"], ["issue", "comment"])

    def test_personal_default_activity_applied(self):
        """个人层 defaults.activity：不写 --activity 就按默认补，并说明来源。"""
        home = tempfile.mkdtemp(prefix="rmx-personal2-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["rules", "init", "--offline", "--json"], env_extra=env)
        udir(home, "rules.personal.json").write_text(json.dumps({
            "defaults": {"activity": "开发"}}, ensure_ascii=False), encoding="utf-8")
        p = run_rmx(["time", "log", "--issue", "1", "--hours", "2", "--comment", "联调",
                     "--dry-run", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(parse_out(p)["data"]["payload"]["time_entry"]["activity_id"], 9)
        self.assertTrue(any("个人默认" in w for w in parse_out(p)["meta"]["warnings"]))

    def test_rules_engine_semantics(self):
        """五要素口径：payload 或当前对象有值即算满足。"""
        sys.path.insert(0, str(ROOT / "scripts"))
        from lib import rules as ruleslib
        rules = {"time_log": {"require": ["issue", "comment"]},
                 "transitions": {"已解决": {"require": ["custom_field:30", "custom_field:25"]}},
                 "labels": {"custom_field:30": "评分", "custom_field:25": "审核人"}}
        self.assertEqual(ruleslib.check_time_log({"issue_id": 1, "comments": "x"}, rules), [])
        self.assertEqual(len(ruleslib.check_time_log({"issue_id": 1}, rules)), 1)
        cur = {"custom_fields": [{"id": 25, "value": "77"}, {"id": 30, "value": ""}]}
        missing, hit = ruleslib.check_transition("已解决", cur, {"custom_fields": [{"id": 30, "value": "A"}]}, rules)
        self.assertEqual((missing, hit), ([], "已解决"))
        missing, _ = ruleslib.check_transition("已解决", {}, {}, rules)
        self.assertEqual(len(missing), 2)
        self.assertEqual(ruleslib.check_transition("进行中", {}, {}, rules), ([], None))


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

    def test_sum(self):
        self.assertEqual(num.sum_hours([1.5, 0.25]), 1.75)


class TestConfigAndAuth(unittest.TestCase):
    def test_config_init_via_stdin(self):
        p = run_rmx(["config", "init", "--url", BASE, "--api-key-stdin"],
                    stdin="secret-key-123\n")
        out = parse_out(p)
        self.assertEqual(out["data"]["profile"], "default")
        self.assertTrue(out["data"]["verified"])
        self.assertNotIn("secret-key-123", p.stdout)

    def test_no_key_usage_error(self):
        p = run_rmx(["--json", "issue", "list"])
        self.assertEqual(p.returncode, 3)
        self.assertEqual(parse_err(p)["error"]["code"], "CONFIG_INCOMPLETE")

    def test_config_update_key_and_ca(self):
        home = tempfile.mkdtemp(prefix="rmx-upd-")
        p = run_rmx(["config", "init", "--url", BASE, "--api-key-stdin"],
                    env_extra={"REDMINE_SUITE_HOME": home}, stdin="k1\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        ca = Path(tempfile.mkdtemp()) / "ca.pem"
        ca.write_text("-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----\n")
        p = run_rmx(["config", "update", "--ca-bundle", str(ca),
                     "--api-key-stdin", "--json"],
                    env_extra={"REDMINE_SUITE_HOME": home}, stdin="k2\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(run_rmx(["config", "show", "--json"],
                                env_extra={"REDMINE_SUITE_HOME": home}))
        self.assertEqual(out["data"]["ca_bundle"], str(ca))

    def test_config_show_masks_key(self):
        home = tempfile.mkdtemp(prefix="rmx-show-")
        run_rmx(["config", "init", "--url", BASE, "--api-key-stdin"],
                env_extra={"REDMINE_SUITE_HOME": home}, stdin="plain-key\n")
        p = run_rmx(["config", "show", "--json"], env_extra={"REDMINE_SUITE_HOME": home})
        self.assertNotIn("plain-key", p.stdout)
        self.assertIn("***", p.stdout)

    def test_default_profile_written_and_used(self):
        """默认身份写进 config.json：不带 --profile 也能直接用，切换时才给参数/环境变量。"""
        home = tempfile.mkdtemp(prefix="rmx-default-")
        env = {"REDMINE_SUITE_HOME": home}
        for prof, key in (("panzhaoguang", "k1-def"), ("ai", "k2-def")):
            run_rmx(["config", "init", "--profile", prof, "--url", BASE,
                     "--api-key-stdin"], env_extra=env, stdin=key + "\n")
        p = run_rmx(["config", "default", "panzhaoguang", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        cfg = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["default_profile"], "panzhaoguang")
        # 不带 --profile：直接用默认身份
        out = parse_out(run_rmx(["config", "show", "--json"], env_extra=env))
        self.assertEqual(out["data"]["profile"], "panzhaoguang")
        # 临时切人：--profile 优先
        out = parse_out(run_rmx(["config", "show", "--profile", "ai", "--json"], env_extra=env))
        self.assertEqual(out["data"]["profile"], "ai")
        # shell 级切换：REDMINE_PROFILE 优先于 config.default_profile
        out = parse_out(run_rmx(["config", "show", "--json"],
                                env_extra={**env, "REDMINE_PROFILE": "ai"}))
        self.assertEqual(out["data"]["profile"], "ai")
        # 改名跟着走
        run_rmx(["config", "rename", "panzhao", "--from", "panzhaoguang", "--json"], env_extra=env)
        cfg = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["default_profile"], "panzhao")
        # 删掉默认身份后要清空默认标记
        run_rmx(["config", "rm", "--profile", "panzhao", "--yes", "--json"], env_extra=env)
        cfg = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        self.assertNotIn("default_profile", cfg)

    def test_project_list_caches_and_agent_can_read(self):
        """project list 要落盘（带参数指纹、1 小时），且第二次命中缓存。"""
        home = tempfile.mkdtemp(prefix="rmx-plist-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        p = run_rmx(["project", "list", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        first = parse_out(p)
        self.assertFalse(first["meta"]["cache"]["hit"])
        path = Path(first["meta"]["cache"]["path"])
        self.assertTrue(path.is_file(), "project list 应写缓存文件")
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["v"], 2)
        self.assertIn("items", raw)
        # 再看一次：命中缓存，且不再发请求也拿得到同样的项目
        second = parse_out(run_rmx(["project", "list", "--json"], env_extra=env))
        self.assertTrue(second["meta"]["cache"]["hit"])
        self.assertEqual(len(second["data"]), len(first["data"]))
        # --refresh 强制重取
        third = parse_out(run_rmx(["project", "list", "--json", "--refresh"], env_extra=env))
        self.assertFalse(third["meta"]["cache"]["hit"])
        # 参数不同就不能复用同一份
        other = parse_out(run_rmx(["project", "list", "--status", "closed", "--json"], env_extra=env))
        self.assertFalse(other["meta"]["cache"]["hit"])

    def test_site_name_in_config(self):
        home = tempfile.mkdtemp(prefix="rmx-site-")
        run_rmx(["config", "init", "--url", BASE, "--api-key-stdin"],
                env_extra={"REDMINE_SUITE_HOME": home}, stdin="k-site\n")
        p = run_rmx(["config", "update", "--site-name", "太原测试企业", "--site-note", "内部 Redmine",
                     "--json"], env_extra={"REDMINE_SUITE_HOME": home})
        self.assertEqual(p.returncode, 0, p.stderr)
        cfg = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        slug = [k for k in cfg["sites"]][0]
        self.assertEqual(cfg["sites"][slug]["name"], "太原测试企业")
        self.assertEqual(cfg["sites"][slug]["note"], "内部 Redmine")
        out = parse_out(run_rmx(["config", "show", "--json"], env_extra={"REDMINE_SUITE_HOME": home}))
        self.assertEqual(out["data"]["site"]["name"], "太原测试企业")
        # 未知字段（手写的）不能被覆盖
        data = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        data["sites"][slug]["owner"] = "运维组"
        (Path(home) / "config.json").write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                                encoding="utf-8")
        run_rmx(["config", "update", "--site-name", "新名字", "--json"],
                env_extra={"REDMINE_SUITE_HOME": home})
        cfg = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["sites"][slug]["name"], "新名字")
        self.assertEqual(cfg["sites"][slug]["owner"], "运维组")

    def test_phantom_profile_not_listed_and_not_created(self):
        """不带 --profile 跑命令，不能凭空造出一个空身份，也不能把空目录算成在册身份。"""
        home = tempfile.mkdtemp(prefix="rmx-phantom-")
        for prof, key in (("panzhaoguang", "k1-phantom"), ("ai", "k2-phantom")):
            p = run_rmx(["config", "init", "--profile", prof, "--url", BASE,
                         "--api-key-stdin"], env_extra={"REDMINE_SUITE_HOME": home}, stdin=key + "\n")
            self.assertEqual(p.returncode, 0, p.stderr)
        # 两个身份时，不带 --profile 应报「未配置」而不是静默用 default
        p = run_rmx(["me", "--json"], env_extra={"REDMINE_SUITE_HOME": home})
        self.assertNotEqual(p.returncode, 0)
        err = parse_err(p)
        self.assertEqual(err["error"]["code"], "CONFIG_INCOMPLETE")
        self.assertIn("panzhaoguang", err["error"]["hint"])   # 提示里要列出可选身份
        # 没有生成 default 的身份目录，占位企业目录也要清干净
        self.assertFalse((Path(home) / "sites" / "_unbound").exists())
        for site in (Path(home) / "sites").iterdir():
            self.assertFalse((site / "users" / "default").exists(),
                             f"不应创建空身份目录: {site}")
        out = parse_out(run_rmx(["config", "profiles", "--json"],
                                env_extra={"REDMINE_SUITE_HOME": home}))
        self.assertEqual(sorted(out["data"]["profiles"]), ["ai", "panzhaoguang"])

    def test_display_name_roundtrip(self):
        home = tempfile.mkdtemp(prefix="rmx-disp-")
        run_rmx(["config", "init", "--url", BASE, "--api-key-stdin"],
                env_extra={"REDMINE_SUITE_HOME": home}, stdin="k-disp\n")
        p = run_rmx(["config", "update", "--display-name", "潘昭光", "--json"],
                    env_extra={"REDMINE_SUITE_HOME": home})
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(run_rmx(["config", "show", "--json"],
                                env_extra={"REDMINE_SUITE_HOME": home}))
        self.assertEqual(out["data"]["display_name"], "潘昭光")
        cfg = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["profiles"]["default"]["display_name"], "潘昭光")

    def test_config_rename_moves_dir_and_credential(self):
        home = tempfile.mkdtemp(prefix="rmx-rename-")
        run_rmx(["config", "init", "--url", BASE, "--api-key-stdin"],
                env_extra={"REDMINE_SUITE_HOME": home}, stdin="k-rename\n")
        old_dir = udir(home, profile="default")
        self.assertTrue(old_dir.is_dir())
        p = run_rmx(["config", "rename", "panzhaoguang", "--json"],
                    env_extra={"REDMINE_SUITE_HOME": home})
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(p)
        self.assertTrue(out["data"]["credential_migrated"])
        self.assertFalse(old_dir.exists())
        self.assertTrue(udir(home, profile="panzhaoguang").is_dir())
        cfg = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        self.assertIn("panzhaoguang", cfg["profiles"])
        self.assertNotIn("default", cfg["profiles"])
        # 凭据跟着走：新身份能直接读到 Key
        p = run_rmx(["config", "show", "--profile", "panzhaoguang", "--json"],
                    env_extra={"REDMINE_SUITE_HOME": home})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("***", p.stdout)
        # 重名要挡住
        q = run_rmx(["config", "rename", "panzhaoguang", "--json"],
                    env_extra={"REDMINE_SUITE_HOME": home})
        self.assertNotEqual(q.returncode, 0)
        self.assertIn(parse_err(q)["error"]["code"], {"PROFILE_EXISTS", "BAD_ARGUMENTS"})
        # 唯一身份时，不带 --profile 也解析到它，不会再凭空建 default
        r = run_rmx(["config", "show", "--json"],
                    env_extra={"REDMINE_SUITE_HOME": home})
        self.assertEqual(parse_out(r)["data"]["profile"], "panzhaoguang")

    def test_setup_needs_config_without_env(self):
        p = run_rmx(["setup", "--json"])
        self.assertEqual(p.returncode, 0)
        self.assertEqual(parse_out(p)["data"]["status"], "needs_config")

    def test_setup_already_configured(self):
        p = run_rmx(["setup", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 0)
        self.assertEqual(parse_out(p)["data"]["status"], "already_configured")

    def test_doctor_reports_auth(self):
        p = run_rmx(["doctor", "--json"], env_extra=online())
        out = parse_out(p)
        self.assertIn("checks", out["data"])

    def test_doctor_covers_python_and_openssl(self):
        """换机器首查项：解释器版本与 openssl 可用性必须出现在体检结果里。"""
        out = parse_out(run_rmx(["doctor", "--json"], env_extra=online()))
        names = {c["name"] for c in out["data"]["checks"]}
        self.assertIn("python", names)
        self.assertIn("openssl", names)

    def test_meta_timezone_shape(self):
        """时区口径必须能一眼看出：客户端、服务器、各自今天、是否同日。"""
        out = parse_out(run_rmx(["meta", "timezone", "--json"], env_extra=online()))
        d = out["data"]
        for k in ("client", "server", "same_day"):
            self.assertIn(k, d)
        self.assertIn("offset", d["client"])
        self.assertIn("today", d["client"])
        self.assertTrue(d["server"]["today_source"] in ("config", "observed", "local-assumed"))

    def test_server_tz_roundtrip(self):
        """显式配置的服务器时区要被记住，并作为 spent_on 口径来源。"""
        home = tempfile.mkdtemp(prefix="rmx-tz-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        p = run_rmx(["config", "update", "--server-tz", "UTC+5:30", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(parse_out(p)["data"]["changed"]["server_tz"], "+05:30")
        d = parse_out(run_rmx(["meta", "timezone", "--json"], env_extra=env))["data"]
        self.assertEqual(d["server"]["offset"], "+05:30")
        self.assertEqual(d["server"]["source"], "config")
        self.assertEqual(d["server"]["today_source"], "config")

    def test_server_tz_negative_offset(self):
        """-12:00 这种以短横线开头的取值不能被 argparse 当成选项。"""
        home = tempfile.mkdtemp(prefix="rmx-tz3-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        p = run_rmx(["config", "update", "--server-tz", "-12:00", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(parse_out(p)["data"]["changed"]["server_tz"], "-12:00")

    def test_server_tz_rejects_garbage(self):
        home = tempfile.mkdtemp(prefix="rmx-tz2-")
        p = run_rmx(["config", "update", "--server-tz", "Mars/Base", "--json"],
                    env_extra={**online(), "REDMINE_SUITE_HOME": home})
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "BAD_ARGUMENTS")

    def test_gbk_console_does_not_crash(self):
        """Windows cp936 控制台下输出 emoji/❗ 不得抛 UnicodeEncodeError。"""
        p = run_rmx(["query", "list", "--json"], env_extra={**online(), "PYTHONIOENCODING": "gbk"})
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(p)
        self.assertTrue(any("u2757" in repr(q.get("name")) or "\u2757" in (q.get("name") or "")
                            for q in out["data"]) or out["data"], "应正常返回查询列表")

    def test_client_cert_config_layers(self):
        cert = Path(tempfile.mkdtemp()) / "client.pem"
        cert.write_text("-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----\n")
        home = tempfile.mkdtemp(prefix="rmx-cert-")
        p = run_rmx(["config", "init", "--url", BASE, "--api-key-stdin",
                     "--client-cert", str(cert), "--json"],
                    env_extra={"REDMINE_SUITE_HOME": home}, stdin="k\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(run_rmx(["config", "show", "--json"],
                                env_extra={"REDMINE_SUITE_HOME": home}))
        self.assertEqual(out["data"]["client_cert"], str(cert))

    def test_mtls_rejects_missing_p12(self):
        p = run_rmx(["mtls", "/tmp/not-a.p12", "--json"])
        self.assertEqual(p.returncode, 2)


class TestIdentity(unittest.TestCase):
    def test_me_is_summary(self):
        out = parse_out(run_rmx(["me", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["login"], "panzh")
        self.assertEqual(out["data"]["memberships"], 1)
        self.assertNotIn("created_on", out["data"])

    def test_me_full_still_redacts_api_key(self):
        p = run_rmx(["me", "--full", "--json"], env_extra=online())
        self.assertIn('"api_key": "***"', p.stdout)
        self.assertNotIn("0123456789abcdef", p.stdout)

    def test_raw_redacts_api_key(self):
        p = run_rmx(["raw", "--path", "/users/current.json", "--json"], env_extra=online())
        self.assertNotIn("0123456789abcdef", p.stdout)

    def test_raw_unknown_path_errors(self):
        p = run_rmx(["raw", "--path", "/nope.json", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 5)
        self.assertEqual(parse_err(p)["error"]["code"], "NOT_FOUND")


class TestProject(unittest.TestCase):
    def test_list_paging(self):
        out = parse_out(run_rmx(["project", "list", "--json"], env_extra=online()))
        self.assertGreater(len(out["data"]), 0)
        self.assertIn("total", out["meta"])

    def test_list_limit(self):
        out = parse_out(run_rmx(["project", "list", "--limit", "2", "--json"],
                                env_extra=online()))
        self.assertEqual(len(out["data"]), 2)

    def test_fields_projection(self):
        out = parse_out(run_rmx(["project", "list", "--fields", "id,name", "--json"],
                                env_extra=online()))
        self.assertEqual(set(out["data"][0]), {"id", "name"})

    def test_show(self):
        out = parse_out(run_rmx(["project", "show", "1", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["id"], 1)

    def test_members(self):
        out = parse_out(run_rmx(["project", "members", "1", "--json"], env_extra=online()))
        self.assertTrue(out["data"])
        self.assertIn("roles", out["data"][0])

    def test_versions(self):
        out = parse_out(run_rmx(["project", "versions", "1", "--json"], env_extra=online()))
        self.assertTrue(out["data"])
        self.assertIn("spent_hours", out["data"][0])

    def test_list_by_group(self):
        out = parse_out(run_rmx(["time", "list", "--group", "创新部",
                                 "--from", "2026-11-01", "--to", "2026-11-30",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["meta"]["group_id"], 1)
        self.assertEqual(out["meta"]["members"], 2)
        self.assertGreater(out["meta"]["hours_total"], 0)

    def test_list_by_group_requires_range(self):
        p = run_rmx(["time", "list", "--group", "创新部", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "RANGE_REQUIRED")

    def test_batch_dry_run(self):
        import tempfile as _tf
        f = _tf.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        f.write('[{"issue":1,"hours":2,"activity":"开发","comment":"a"},'
                '{"issue":2,"hours":1,"activity":"开发","comment":"b"}]')
        f.close()
        out = parse_out(run_rmx(["time", "log", "--batch", f.name, "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["count"], 2)
        self.assertEqual(out["data"]["payloads"][0]["time_entry"]["hours"], 2.0)

    def test_batch_writes(self):
        import tempfile as _tf
        f = _tf.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        f.write('[{"issue":1,"hours":2,"activity":"开发","comment":"x"},'
                '{"issue":1,"hours":3,"activity":"开发","comment":"y"}]')
        f.close()
        out = parse_out(run_rmx(["time", "log", "--batch", f.name, "--yes", "--json"],
                                env_extra=online()))
        self.assertEqual(out["meta"]["written"], 2)

    def test_batch_dedupe_skips(self):
        import tempfile as _tf
        f = _tf.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        f.write('[{"issue":1,"hours":8,"spent_on":"2026-11-10","activity":"9"}]')
        f.close()
        out = parse_out(run_rmx(["time", "log", "--batch", f.name, "--yes", "--json"],
                                env_extra=online()))
        self.assertEqual(out["meta"]["skipped"], 1)

    def test_batch_bad_file(self):
        p = run_rmx(["time", "log", "--batch", "/nonexistent.json", "--json"],
                    env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "BAD_BATCH")

    def test_batch_transition_dry_run(self):
        out = parse_out(run_rmx(["issue", "transition", "--ids", "1,2",
                                 "--to", "已解决", "--dry-run", "--json"], env_extra=online()))
        self.assertTrue(out["data"]["planned"] or out["data"]["skipped"])

    def test_batch_transition_writes(self):
        out = parse_out(run_rmx(["issue", "transition", "--ids", "1,2",
                                 "--to", "已解决", "--yes", "--json"], env_extra=online()))
        self.assertIn("updated", out["meta"])

    def test_log_dedupe_skips_existing(self):
        out = parse_out(run_rmx(["time", "log", "--issue", "1", "--hours", "8",
                                 "--spent-on", "2026-11-10", "--activity", "9",
                                 "--dedupe", "--yes", "--json"], env_extra=online()))
        self.assertTrue(out["data"]["skipped"])
        self.assertEqual(out["data"]["reason"], "ALREADY_LOGGED")

    def test_update_dry_run(self):
        out = parse_out(run_rmx(["project", "update", "1", "--name", "新名", "--dry-run",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["project"]["name"], "新名")
        self.assertIn("current", out["data"])

    def test_update_requires_change(self):
        p = run_rmx(["project", "update", "1", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "NOTHING_TO_UPDATE")

    def test_update_ok(self):
        p = run_rmx(["project", "update", "1", "--desc", "说明", "--yes", "--json"],
                    env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)


class TestLocalEnv(unittest.TestCase):
    """本机数据目录：.local.env 的生成/读取/优先级。"""

    def _py(self, code, env):
        base = {k: v for k, v in os.environ.items() if k != "REDMINE_SUITE_HOME"}
        base.update(env)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=base,
                           cwd=str(ROOT))
        return p

    def test_generates_default_when_missing(self):
        d = tempfile.mkdtemp(prefix="rmx-localenv-")
        f = Path(d) / ".local.env"
        code = ("import sys;sys.path.insert(0,'scripts');"
                "from lib import localenv;localenv.ensure();print(localenv.env_path())")
        out = self._py(code, {"REDMINE_LOCAL_ENV": str(f), "HOME": d})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(f.exists(), "首次运行应生成 .local.env")
        text = f.read_text(encoding="utf-8")
        self.assertIn("REDMINE_SUITE_HOME=", text)
        self.assertIn(d, text)          # 默认值随 HOME 变
        self.assertNotIn("~", text)     # 写绝对值，不写字面 ~

    def test_file_value_used_by_home_dir(self):
        d = tempfile.mkdtemp(prefix="rmx-localenv-")
        f = Path(d) / ".local.env"
        f.write_text("# 本机\nREDMINE_SUITE_HOME='/tmp/rmx-data-x'\n", encoding="utf-8")
        code = ("import sys;sys.path.insert(0,'scripts');"
                "from lib import config;print(config.home_dir())")
        out = self._py(code, {"REDMINE_LOCAL_ENV": str(f)})
        self.assertEqual(out.stdout.strip(), "/tmp/rmx-data-x")

    def test_env_var_beats_file(self):
        d = tempfile.mkdtemp(prefix="rmx-localenv-")
        f = Path(d) / ".local.env"
        f.write_text("REDMINE_SUITE_HOME=/tmp/from-file\n", encoding="utf-8")
        code = ("import sys;sys.path.insert(0,'scripts');"
                "from lib import config;print(config.home_dir())")
        out = self._py(code, {"REDMINE_LOCAL_ENV": str(f), "REDMINE_SUITE_HOME": "/tmp/from-env"})
        self.assertEqual(out.stdout.strip(), "/tmp/from-env")

    def test_unwritable_home_reports_clearly(self):
        d = tempfile.mkdtemp(prefix="rmx-localenv-")
        blocker = Path(d) / "blocker"
        blocker.write_text("x", encoding="utf-8")          # 占位，让它不能当目录用
        f = Path(d) / ".local.env"
        f.write_text(f"REDMINE_SUITE_HOME={blocker}/sub\n", encoding="utf-8")
        code = ("import sys;sys.path.insert(0,'scripts');from lib import localenv;"
                "from lib.errors import RedmineError\n"
                "try:\n    localenv.apply()\nexcept RedmineError as e:\n"
                "    print(e.code, e.exit_code)")
        out = self._py(code, {"REDMINE_LOCAL_ENV": str(f)})
        self.assertIn("HOME_UNWRITABLE", out.stdout)
        self.assertNotIn("Traceback", out.stderr)


class TestIssueRead(unittest.TestCase):
    def test_create_resolves_assignee_name(self):
        """--assignee 传姓名要先解析成 id，不能把中文名当 id 发给服务端。"""
        out = parse_out(run_rmx(["issue", "create", "--project", "1", "--subject", "x",
                                 "--assignee", "成员1号", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["assigned_to_id"], 11)

    def test_update_resolves_assignee_name(self):
        out = parse_out(run_rmx(["issue", "update", "1", "--assignee", "成员0号",
                                 "--dry-run", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["assigned_to_id"], 10)

    def test_list_default_open_only(self):
        out = parse_out(run_rmx(["issue", "list", "--json"], env_extra=online()))
        self.assertTrue(all(i["status"] for i in out["data"]))
        self.assertEqual(out["meta"]["status_filter"], "open")
        full = parse_out(run_rmx(["issue", "list", "--full", "--json"], env_extra=online()))
        self.assertFalse(any(i["status"]["is_closed"] for i in full["data"]))
        # 空字符串也按 open 处理，不能变成"全部"
        out2 = parse_out(run_rmx(["issue", "list", "--status", "", "--json"], env_extra=online()))
        self.assertEqual(out2["meta"]["status_filter"], "open")

    def test_list_all_status_includes_closed(self):
        out = parse_out(run_rmx(["issue", "list", "--status", "*", "--full", "--json"],
                                env_extra=online()))
        self.assertEqual(out["meta"]["status_filter"], "*")
        self.assertTrue(any(i["status"]["is_closed"] for i in out["data"]))
        self.assertTrue(any("已关闭" in w for w in out["meta"].get("warnings", [])))

    def test_list_closed_only(self):
        out = parse_out(run_rmx(["issue", "list", "--status", "closed", "--full", "--json"],
                                env_extra=online()))
        self.assertTrue(out["data"])
        self.assertTrue(all(i["status"]["is_closed"] for i in out["data"]))

    def test_list_default_is_summary_projection(self):
        out = parse_out(run_rmx(["issue", "list", "--json"], env_extra=online()))
        self.assertLessEqual(len(out["data"][0]), 12)

    def test_list_limit(self):
        out = parse_out(run_rmx(["issue", "list", "--limit", "3", "--json"],
                                env_extra=online()))
        self.assertEqual(len(out["data"]), 3)

    def test_list_me(self):
        out = parse_out(run_rmx(["issue", "list", "--assigned", "me", "--json"],
                                env_extra=online()))
        self.assertIsInstance(out["data"], list)

    def test_list_date_filter_urlencoded(self):
        out = parse_out(run_rmx(["issue", "list", "--updated", ">=2026-11-01", "--json"],
                                env_extra=online()))
        self.assertIsInstance(out["data"], list)

    def test_list_md(self):
        p = run_rmx(["issue", "list", "--limit", "2", "--md"], env_extra=online())
        self.assertIn("| # |", p.stdout)

    def test_show_brief(self):
        out = parse_out(run_rmx(["issue", "show", "1", "--brief", "--json"],
                                env_extra=online()))
        self.assertLessEqual(len(out["data"]), 14)
        self.assertNotIn("journals", out["data"])

    def test_show_max_desc(self):
        out = parse_out(run_rmx(["issue", "show", "1", "--max-desc", "10", "--json"],
                                env_extra=online()))
        desc = out["data"].get("description") or ""
        self.assertLessEqual(len(desc), 20)

    def test_show_full_keeps_description(self):
        out = parse_out(run_rmx(["issue", "show", "1", "--full", "--json"],
                                env_extra=online()))
        self.assertIn("description", out["data"])

    def test_show_journals(self):
        out = parse_out(run_rmx(["issue", "show", "1", "--include", "journals", "--json"],
                                env_extra=online()))
        self.assertTrue(out["data"].get("journals"))


class TestIssueWrite(unittest.TestCase):
    def test_create_dry_run(self):
        out = parse_out(run_rmx(["issue", "create", "--project", "1", "--subject", "s",
                                 "--tracker", "1", "--dry-run", "--json"], env_extra=online()))
        self.assertTrue(out["data"]["dry_run"])

    def test_truncation_not_applied_to_dry_run_payload(self):
        long_subject = "x" * 200
        out = parse_out(run_rmx(["issue", "create", "--project", "1",
                                 "--subject", long_subject, "--dry-run", "--max-desc", "5",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["subject"], long_subject)

    def test_create_non_tty_requires_yes(self):
        p = run_rmx(["issue", "create", "--project", "1", "--subject", "s", "--json"],
                    env_extra=online())
        self.assertEqual(p.returncode, 10)
        self.assertIn("--yes", parse_err(p)["error"]["message"])

    def test_create_with_yes(self):
        out = parse_out(run_rmx(["issue", "create", "--project", "1", "--subject", "新问题",
                                 "--tracker", "1", "--yes", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["subject"], "新问题")

    def test_create_blank_subject_usage_error(self):
        p = run_rmx(["issue", "create", "--project", "1", "--subject", "",
                     "--tracker", "1", "--yes", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "MISSING_SUBJECT")

    def test_update_requires_change(self):
        p = run_rmx(["issue", "update", "1", "--yes", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "NOTHING_TO_UPDATE")

    def test_update_ok(self):
        p = run_rmx(["issue", "update", "1", "--progress", "50", "--yes", "--json"],
                    env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_transition_ok(self):
        p = run_rmx(["issue", "transition", "1", "--to", "2", "--yes", "--json"],
                    env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_subtask_dry_run_inherits_project(self):
        out = parse_out(run_rmx(["issue", "subtask", "--parent", "1", "--subject", "子",
                                 "--dry-run", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["parent_issue_id"], 1)
        self.assertIsNotNone(out["data"]["payload"]["issue"]["project_id"])

    def test_subtask_requires_subject(self):
        p = run_rmx(["issue", "subtask", "--parent", "1", "--subject", "",
                     "--dry-run", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)

    def test_transition_unknown_status(self):
        p = run_rmx(["issue", "transition", "1", "--to", "999", "--yes", "--json"],
                    env_extra=online())
        self.assertEqual(p.returncode, 6)
        self.assertEqual(parse_err(p)["error"]["code"], "TRANSITION_NOT_ALLOWED")


class TestNameResolution(unittest.TestCase):
    """名称 → id：命令里可以直接写中文/英文名称，不必先查 id。"""

    def test_tracker_name(self):
        out = parse_out(run_rmx(["issue", "create", "--project", "1", "--subject", "x",
                                 "--tracker", "需求", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["tracker_id"], 3)

    def test_priority_name(self):
        out = parse_out(run_rmx(["issue", "create", "--project", "1", "--subject", "x",
                                 "--priority", "High", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["priority_id"], 5)

    def test_status_name(self):
        out = parse_out(run_rmx(["issue", "create", "--project", "1", "--subject", "x",
                                 "--status", "Closed", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["status_id"], 5)

    def test_assignee_by_name(self):
        out = parse_out(run_rmx(["issue", "create", "--project", "1", "--subject", "x",
                                 "--assignee", "成员1号", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["assigned_to_id"], 11)

    def test_activity_by_name(self):
        out = parse_out(run_rmx(["time", "log", "--issue", "1", "--hours", "1",
                                 "--activity", "开发", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["time_entry"]["activity_id"], 9)

    def test_user_by_name(self):
        out = parse_out(run_rmx(["time", "log", "--project", "1", "--hours", "1",
                                 "--user", "成员0号", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["time_entry"]["user_id"], 10)

    def test_unknown_name_lists_choices(self):
        p = run_rmx(["issue", "create", "--project", "1", "--subject", "x",
                     "--tracker", "不存在的跟踪器", "--dry-run", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        err = parse_err(p)
        self.assertEqual(err["error"]["code"], "UNKNOWN_NAME")
        self.assertIn("Bug", err["error"]["hint"])

    def test_project_name_with_space_and_cjk(self):
        out = parse_out(run_rmx(["issue", "create", "--project", "VPP DR 平台",
                                 "--subject", "x", "--dry-run", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["project_id"], 1)

    def test_project_identifier(self):
        out = parse_out(run_rmx(["issue", "create", "--project", "vpp-dr",
                                 "--subject", "x", "--dry-run", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["project_id"], 1)


class TestDefaultProject(unittest.TestCase):
    def test_default_project_used_when_omitted(self):
        home = tempfile.mkdtemp(prefix="rmx-dp-")
        env = online(REDMINE_SUITE_HOME=home)
        run_rmx(["config", "init", "--url", BASE, "--api-key-stdin", "--json"],
                env_extra=env, stdin="k\n")
        p = run_rmx(["config", "update", "--default-project", "2", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = parse_out(run_rmx(["issue", "create", "--subject", "x", "--dry-run", "--json"],
                                env_extra=env))
        self.assertEqual(out["data"]["payload"]["issue"]["project_id"], 2)


class TestShortcuts(unittest.TestCase):
    def test_close_picks_closed_status(self):
        out = parse_out(run_rmx(["issue", "close", "1", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["status_id"], 5)

    def test_reopen_picks_open_status(self):
        out = parse_out(run_rmx(["issue", "reopen", "1", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["status_id"], 2)

    def test_assign_by_name(self):
        out = parse_out(run_rmx(["issue", "assign", "1", "--assignee", "成员0号",
                                 "--dry-run", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["assigned_to_id"], 10)

    def test_comment(self):
        out = parse_out(run_rmx(["issue", "comment", "1", "--note", "hi", "--dry-run",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["issue"]["notes"], "hi")


class TestTime(unittest.TestCase):
    def test_entries_mixed_hours(self):
        out = parse_out(run_rmx(["time", "list", "--json"], env_extra=online()))
        self.assertTrue(all(e.get("hours_value") is not None for e in out["data"]))

    def test_list_limit(self):
        out = parse_out(run_rmx(["time", "list", "--limit", "2", "--json"],
                                env_extra=online()))
        self.assertEqual(len(out["data"]), 2)

    def test_log_requires_hours(self):
        p = run_rmx(["time", "log", "--issue", "1", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertIn("--hours", p.stderr)

    def test_log_target_exclusive(self):
        p = run_rmx(["time", "log", "--hours", "1", "--issue", "1",
                     "--project", "1", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)

    def test_log_comment_too_long(self):
        p = run_rmx(["time", "log", "--hours", "1", "--issue", "1",
                     "--comment", "x" * 300, "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "COMMENT_TOO_LONG")

    def test_log_dry_run(self):
        out = parse_out(run_rmx(["time", "log", "--hours", "1", "--issue", "1",
                                 "--dry-run", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["time_entry"]["hours"], 1.0)

    def test_update_dry_run(self):
        out = parse_out(run_rmx(["time", "update", "1", "--hours", "3", "--dry-run",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["payload"]["time_entry"]["hours"], 3.0)
        self.assertIn("current", out["data"])

    def test_update_requires_change(self):
        p = run_rmx(["time", "update", "1", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "NOTHING_TO_UPDATE")

    def test_update_ok(self):
        p = run_rmx(["time", "update", "1", "--hours", "4", "--yes", "--json"],
                    env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_log_ok(self):
        out = parse_out(run_rmx(["time", "log", "--hours", "1.5", "--issue", "1",
                                 "--yes", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["hours"], 1.5)


def mock_state():
    import urllib.request
    with urllib.request.urlopen(f"{BASE}/_state", timeout=10) as r:
        return json.loads(r.read().decode())


class TestProjectBundle(unittest.TestCase):
    """项目配置包 + 本地书签。"""

    def test_info_bundle(self):
        out = parse_out(run_rmx(["project", "info", "1", "--json"], env_extra=online()))
        d = out["data"]
        self.assertEqual(d["id"], 1)
        for key in ("trackers", "modules", "categories", "members", "versions"):
            self.assertIn(key, d)
        self.assertTrue(d["members"])

    def test_info_section(self):
        out = parse_out(run_rmx(["project", "info", "1", "--section", "members", "--json"],
                                env_extra=online()))
        self.assertIsInstance(out["data"], list)

    def test_versions_from_bundle(self):
        out = parse_out(run_rmx(["project", "versions", "1", "--json"], env_extra=online()))
        self.assertTrue(out["data"])
        self.assertIn("name", out["data"][0])



class TestResolve(unittest.TestCase):
    """resolve：只回 id，不拉整表。"""

    def test_project(self):
        out = parse_out(run_rmx(["resolve", "project", "VPP DR 平台", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["kind"], "project")
        self.assertEqual(out["data"]["id"], 1)   # 名称可能被其他用例改过，只校验 id

    def test_query(self):
        out = parse_out(run_rmx(["resolve", "query", "A1", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["id"], 1)

    def test_user_via_members_without_users_api(self):
        out = parse_out(run_rmx(["resolve", "user", "成员0号", "--project", "1", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["id"], 10)

    def test_unknown(self):
        p = run_rmx(["resolve", "project", "不存在的项目", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "UNKNOWN_NAME")


class TestCacheCommands(unittest.TestCase):
    """cache status / sync / path：给 agent 直接读的快照。"""

    def test_path(self):
        p = run_rmx(["cache", "path"], env_extra=online())
        self.assertEqual(p.returncode, 0)
        self.assertIn("cache", p.stdout)

    def test_sync_then_status(self):
        home = tempfile.mkdtemp(prefix="rmx-cachesync-")
        env = dict(online(), REDMINE_SUITE_HOME=home)
        out = parse_out(run_rmx(["cache", "sync", "--only", "project,query,status",
                                 "--json"], env_extra=env))
        self.assertEqual(out["meta"]["synced"], 3)
        st = parse_out(run_rmx(["cache", "status", "--json"], env_extra=env))
        rows = {r["kind"]: r for r in st["data"]}
        self.assertGreater(rows["project"]["count"], 0)
        self.assertFalse(rows["project"]["stale"])
        self.assertTrue(rows["project"]["path"].endswith("project.json"))

    def test_project_members_cached(self):
        home = tempfile.mkdtemp(prefix="rmx-mem-")
        env = dict(online(), REDMINE_SUITE_HOME=home)
        first = parse_out(run_rmx(["project", "members", "1", "--json"], env_extra=env))
        self.assertTrue(first["data"])
        before = mock_state().get("get_memberships", 0)
        again = parse_out(run_rmx(["project", "members", "1", "--json"], env_extra=env))
        self.assertEqual(len(again["data"]), len(first["data"]))
        self.assertEqual(mock_state().get("get_memberships", 0), before)

    def test_sync_unknown_kind(self):
        p = run_rmx(["cache", "sync", "--only", "nope", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "UNKNOWN_CACHE_KIND")


class TestLocalCache(unittest.TestCase):
    """项目/查询列表本地缓存：默认命中、--refresh 绕过、写后失效。"""

    def _home(self):
        return tempfile.mkdtemp(prefix="rmx-cache-")

    def test_project_show_by_name(self):
        out = parse_out(run_rmx(["project", "show", "VPP DR 平台", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["id"], 1)

    def test_second_call_uses_cache(self):
        home = self._home()
        env = dict(online(), REDMINE_SUITE_HOME=home)
        run_rmx(["project", "show", "VPP DR 平台", "--json"], env_extra=env)
        before = mock_state().get("get_projects", 0)
        run_rmx(["project", "show", "VPP DR 平台", "--json"], env_extra=env)
        self.assertEqual(mock_state().get("get_projects", 0), before)

    def test_refresh_forces_fetch(self):
        home = self._home()
        env = dict(online(), REDMINE_SUITE_HOME=home)
        run_rmx(["project", "show", "VPP DR 平台", "--json"], env_extra=env)
        before = mock_state().get("get_projects", 0)
        run_rmx(["project", "show", "VPP DR 平台", "--json", "--refresh"], env_extra=env)
        self.assertGreater(mock_state().get("get_projects", 0), before)

    def test_project_rename_invalidates_cache(self):
        home = self._home()
        env = dict(online(), REDMINE_SUITE_HOME=home)
        run_rmx(["project", "show", "VPP DR 平台", "--json"], env_extra=env)
        parse_out(run_rmx(["project", "update", "1", "--name", "VPP DR 平台2",
                           "--yes", "--json"], env_extra=env))
        out = parse_out(run_rmx(["project", "show", "VPP DR 平台2", "--json"],
                                env_extra=env))
        self.assertEqual(out["data"]["id"], 1)

    def test_query_name_uses_cache(self):
        home = self._home()
        env = dict(online(), REDMINE_SUITE_HOME=home)
        run_rmx(["issue", "list", "--query", "A1-我被指派的问题", "--limit", "1",
                 "--json"], env_extra=env)
        before = mock_state().get("get_queries", 0)
        out = parse_out(run_rmx(["issue", "list", "--query", "A1-我被指派的问题",
                                 "--limit", "1", "--json"], env_extra=env))
        self.assertEqual(out["meta"]["query_id"], 1)
        self.assertEqual(mock_state().get("get_queries", 0), before)


class TestSavedQueries(unittest.TestCase):
    """已存查询：列出来 + 按 id/名称调用。"""

    def test_query_list(self):
        out = parse_out(run_rmx(["query", "list", "--json"], env_extra=online()))
        self.assertEqual(len(out["data"]), 3)
        self.assertIn("name", out["data"][0])

    def test_issue_list_by_query_name(self):
        out = parse_out(run_rmx(["issue", "list", "--query", "A1-我被指派的问题",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["meta"]["query_id"], 1)
        self.assertTrue(out["data"])

    def test_issue_list_by_query_id(self):
        out = parse_out(run_rmx(["issue", "list", "--query", "1", "--json"],
                                env_extra=online()))
        self.assertEqual(out["meta"]["query_id"], 1)

    def test_query_unknown_lists_options(self):
        p = run_rmx(["issue", "list", "--query", "不存在"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        err = parse_err(p)["error"]
        self.assertEqual(err["code"], "UNKNOWN_NAME")
        self.assertIn("A1-我被指派的问题", err["hint"])

    def test_query_ignores_conflicting_filters(self):
        out = parse_out(run_rmx(["issue", "list", "--query", "1", "--status", "closed",
                                 "--json"], env_extra=online()))
        self.assertTrue(any("--status" in w for w in out["meta"]["warnings"]))


class TestMeta(unittest.TestCase):
    def test_all_meta_endpoints(self):
        for name in ("statuses", "trackers", "priorities", "activities"):
            out = parse_out(run_rmx(["meta", name, "--json"], env_extra=online()))
            self.assertGreater(len(out["data"]), 0, name)


class TestOutputContract(unittest.TestCase):
    def test_compact_is_single_line(self):
        p = run_rmx(["issue", "list", "--limit", "1", "--compact", "--quiet"],
                    env_extra=online())
        self.assertEqual(len(p.stdout.strip().splitlines()), 1)

    def test_quiet_keeps_warnings(self):
        p = run_rmx(["issue", "list", "--status", "all", "--quiet", "--json"],
                    env_extra=online())
        out = parse_err(p)
        self.assertNotIn("meta", out)

    def test_quiet_no_meta_without_warnings(self):
        out = parse_out(run_rmx(["meta", "statuses", "--quiet", "--json"], env_extra=online()))
        self.assertNotIn("meta", out)

    def test_key_never_leaks_in_output(self):
        for args in (["me", "--json"], ["doctor", "--json"], ["config", "show", "--json"]):
            p = run_rmx(args, env_extra=online())
            self.assertNotIn("test-key", p.stdout, args)

    def test_data_matches_requested_endpoint(self):
        out = parse_out(run_rmx(["meta", "statuses", "--json"], env_extra=online()))
        self.assertTrue(all("name" in s for s in out["data"]))


class TestJqAndFormats(unittest.TestCase):
    """内置 --jq 子集与 -o 统一格式开关。"""

    def test_jq_field_list(self):
        p = run_rmx(["issue", "list", "--limit", "3", "--jq", ".[].id"], env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(p.stdout.strip().splitlines()), 3)

    def test_jq_select(self):
        p = run_rmx(["issue", "list", "--limit", "10", "--jq",
                     ".[] | select(.id > 0) | .id"], env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(p.stdout.strip().splitlines()), 10)

    def test_jq_alternative(self):
        p = run_rmx(["issue", "list", "--limit", "3", "--jq",
                     ".[] | .nope // .id"], env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(p.stdout.strip().splitlines()), 3)

    def test_jq_sort_slice_first(self):
        out = parse_out(run_rmx(["issue", "list", "--limit", "5", "--jq",
                                 "sort_by(.id) | first | .id"], env_extra=online()))
        self.assertIsInstance(out, int)

    def test_jq_array_collect(self):
        out = parse_out(run_rmx(["issue", "list", "--limit", "3", "--jq",
                                 "[.[] | .id]"], env_extra=online()))
        self.assertEqual(len(out), 3)

    def test_jq_bad_expr_fails_before_write(self):
        p = run_rmx(["issue", "transition", "1", "--to", "已解决",
                     "--jq", "select(", "--yes"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "JQ_INVALID")

    def test_jq_csv_with_summary_fields(self):
        p = run_rmx(["issue", "list", "--limit", "2", "--jq",
                     ".[] | [.id, .status] | @csv"], env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(",", p.stdout.splitlines()[0])

    def test_jq_raw_object_with_full(self):
        p = run_rmx(["issue", "list", "--limit", "2", "--full", "--jq",
                     ".[] | [.id, .status.name] | @tsv"], env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("\t", p.stdout)

    def test_jq_on_me(self):
        p = run_rmx(["me", "-q", ".login"], env_extra=online())
        self.assertEqual(p.stdout.strip(), "panzh")

    def test_jq_length(self):
        p = run_rmx(["issue", "list", "--limit", "3", "-q", "length"], env_extra=online())
        self.assertEqual(p.stdout.strip(), "3")

    def test_jq_invalid_fails_before_request(self):
        p = run_rmx(["issue", "list", "-q", ".[] | $bad("], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "JQ_INVALID")

    def test_output_table_equals_md(self):
        p = run_rmx(["issue", "list", "--limit", "2", "-o", "table"], env_extra=online())
        self.assertIn("| # |", p.stdout)

    def test_output_compact_single_line(self):
        p = run_rmx(["issue", "list", "--limit", "1", "-o", "compact"], env_extra=online())
        self.assertEqual(len(p.stdout.strip().splitlines()), 1)

    def test_output_bad_format(self):
        p = run_rmx(["me", "-o", "csv"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "BAD_OUTPUT_FORMAT")


class TestNeutralize(unittest.TestCase):
    """服务端文本里的控制符不能原样打到终端。"""

    def test_escape_and_bidi_removed(self):
        from lib import output
        out = output.neutralize("a\x1b[31mb\u202ec")
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\u202e", out)
        self.assertIn("^[", out)

    def test_normal_text_untouched(self):
        from lib import output
        self.assertEqual(output.neutralize("正常中文 abc"), "正常中文 abc")


class TestAttachments(unittest.TestCase):
    def test_get_metadata(self):
        out = parse_out(run_rmx(["attachments", "get", "1", "--json"], env_extra=online()))
        self.assertEqual(out["data"]["filename"], "note.txt")
        self.assertIn("content_url", out["data"])

    def test_download_to_dir(self):
        d = tempfile.mkdtemp(prefix="rmx-dl-")
        out = parse_out(run_rmx(["attachments", "download", "1", "-d", d, "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["bytes"], 13)
        with open(Path(d) / "note.txt", "rb") as fh:
            self.assertEqual(fh.read(), b"hello redmine")

    def test_download_refuses_overwrite(self):
        d = tempfile.mkdtemp(prefix="rmx-dl2-")
        (Path(d) / "note.txt").write_text("old")
        p = run_rmx(["attachments", "download", "1", "-d", d, "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "ALREADY_EXISTS")

    def test_download_clobber(self):
        d = tempfile.mkdtemp(prefix="rmx-dl3-")
        (Path(d) / "note.txt").write_text("old")
        out = parse_out(run_rmx(["attachments", "download", "1", "-d", d, "--clobber",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["bytes"], 13)

    def test_issue_attach_dry_run(self):
        f = Path(tempfile.mkdtemp()) / "a.txt"
        f.write_text("x")
        out = parse_out(run_rmx(["issue", "attach", "1", "--file", str(f), "--dry-run",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["method"], "POST+PUT")

    def test_issue_attach_missing_file(self):
        p = run_rmx(["issue", "attach", "1", "--file", "/nope/x.txt", "--yes", "--json"],
                    env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "FILE_NOT_FOUND")


class TestDeleteCommands(unittest.TestCase):
    def test_issue_delete_dry_run(self):
        out = parse_out(run_rmx(["issue", "delete", "1", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["method"], "DELETE")

    def test_issue_delete_requires_yes(self):
        p = run_rmx(["issue", "delete", "1", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 10)

    def test_issue_delete_ok(self):
        p = run_rmx(["issue", "delete", "1", "--yes", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_time_delete_ok(self):
        out = parse_out(run_rmx(["time", "delete", "1", "--yes", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["type"], "time_entry")


class TestSearch(unittest.TestCase):
    def test_search_returns_rows(self):
        out = parse_out(run_rmx(["search", "测试", "--limit", "5", "--json"],
                                env_extra=online()))
        self.assertEqual(len(out["data"]), 2)
        self.assertEqual(out["meta"]["total"], 2)

    def test_search_scope_and_project(self):
        out = parse_out(run_rmx(["search", "测试", "--scope", "issues", "--project", "1",
                                 "--json"], env_extra=online()))
        self.assertTrue(out["data"])

    def test_search_md(self):
        p = run_rmx(["search", "测试", "--md"], env_extra=online())
        self.assertIn("| 类型 |", p.stdout)


class TestWiki(unittest.TestCase):
    def test_list(self):
        out = parse_out(run_rmx(["wiki", "list", "1", "--json"], env_extra=online()))
        self.assertEqual(out["data"][0]["title"], "Home")

    def test_show(self):
        out = parse_out(run_rmx(["wiki", "show", "1", "Home", "--json"], env_extra=online()))
        self.assertIn("正文", out["data"]["text"])

    def test_show_missing(self):
        p = run_rmx(["wiki", "show", "1", "Missing", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 5)

    def test_save_dry_run(self):
        out = parse_out(run_rmx(["wiki", "save", "1", "Home", "--text", "hi", "--dry-run",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["text_chars"], 2)

    def test_save_update_existing(self):
        out = parse_out(run_rmx(["wiki", "save", "1", "Home", "--text", "hi", "--yes",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["method"], "PUT")

    def test_save_creates_when_404(self):
        out = parse_out(run_rmx(["wiki", "save", "1", "新页面", "--text", "hi", "--yes",
                                 "--json"], env_extra=online()))
        self.assertEqual(out["data"]["method"], "POST")

    def test_save_requires_text(self):
        p = run_rmx(["wiki", "save", "1", "Home", "--yes", "--json"], env_extra=online())
        self.assertEqual(p.returncode, 2)

    def test_delete_dry_run(self):
        out = parse_out(run_rmx(["wiki", "delete", "1", "Home", "--dry-run", "--json"],
                                env_extra=online()))
        self.assertEqual(out["data"]["method"], "DELETE")


class TestAgentErgonomics(unittest.TestCase):
    """Agent 友好性回归：默认窄输出、错误契约、二进制冲突、体积护栏。"""

    def test_project_list_defaults_to_summary(self):
        out = parse_out(run_rmx(["project", "list", "--json"], env_extra=online()))
        self.assertEqual(set(out["data"][0]),
                         {"id", "identifier", "name", "status", "parent", "updated_on"})
        self.assertTrue(out["meta"]["summary_projection"])

    def test_project_list_full_keeps_nested(self):
        out = parse_out(run_rmx(["project", "list", "--full", "--limit", "1", "--json"],
                                env_extra=online()))
        self.assertIn("trackers", out["data"][0])

    def test_time_list_warns_without_range(self):
        out = parse_out(run_rmx(["time", "list", "--json"], env_extra=online()))
        self.assertTrue(any("时间范围" in w for w in out["meta"]["warnings"]))
        self.assertIn("total", out["meta"])

    def test_time_list_no_warning_with_range(self):
        out = parse_out(run_rmx(["time", "list", "--from", "2026-11-01",
                                 "--to", "2026-11-30", "--json"], env_extra=online()))
        self.assertFalse(any("时间范围" in w for w in out["meta"].get("warnings", [])))

    def test_missing_global_value_is_json(self):
        p = run_rmx(["issue", "list", "--fields"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "BAD_ARGUMENTS")

    def test_unknown_option_is_json(self):
        p = run_rmx(["issue", "list", "--bogus"], env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "BAD_ARGUMENTS")

    def test_issue_show_has_url(self):
        out = parse_out(run_rmx(["issue", "show", "1", "--brief", "--json"],
                                env_extra=online()))
        self.assertTrue(out["data"]["url"].endswith("/issues/1"))

    def test_meta_refresh(self):
        out = parse_out(run_rmx(["meta", "statuses", "--refresh", "--json"],
                                env_extra=online()))
        self.assertTrue(out["data"])

    def test_raw_max_bytes_truncates_list(self):
        out = parse_out(run_rmx(["raw", "--path", "/issues.json", "--max-bytes", "600",
                                 "--json"], env_extra=online()))
        self.assertTrue(out["meta"]["truncated"])
        self.assertLess(out["meta"]["returned"], out["meta"]["total"])

    def test_binary_stdout_conflict(self):
        p = run_rmx(["attachments", "download", "1", "--path", "-", "--jq", ".bytes"],
                    env_extra=online())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(parse_err(p)["error"]["code"], "BINARY_STDOUT_CONFLICT")


class TestRemovedCommands(unittest.TestCase):
    """已裁掉的功能必须干净报错，不能残留半个命令。"""

    def test_removed_subcommands_gone(self):
        for args in (["report", "product"], ["prefs", "show"], ["digest", "--json"],
                     ["issue", "tree"], ["time", "summary"], ["member", "load"],
                     ["install"], ["start"], ["project", "load", "1"]):
            p = run_rmx(args + ["--json"], env_extra=online())
            self.assertEqual(p.returncode, 2, f"{args} 未被移除")


class TestBuildVersionSync(unittest.TestCase):
    """SKILL.md 的 version 必须与 _meta.json 同源，出包前自动回写。"""

    def test_sync_skill_version_rewrites_frontmatter(self):
        import tempfile, importlib.util, pathlib, shutil
        root = pathlib.Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location("build_dist", root / "dev" / "build_dist.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            shutil.copy(root / "SKILL.md", tmp / "SKILL.md")
            (tmp / "_meta.json").write_text('{"version": "9.9.9"}', encoding="utf-8")
            mod.SKILL_DIR = tmp
            self.assertTrue(mod.sync_skill_version(mod.version()))
            head = (tmp / "SKILL.md").read_text(encoding="utf-8").split("---")[1]
            self.assertIn("version: 9.9.9", head)
            self.assertIn("name: redmine-suite", head)
            self.assertIn("description:", head)
            self.assertFalse(mod.sync_skill_version(mod.version()))


class TestLayoutTwoLevels(unittest.TestCase):
    """目录两级：先企业（sites/<slug>），再用户（users/<login>）；证书属于企业。"""

    def test_init_creates_site_then_user(self):
        home = tempfile.mkdtemp(prefix="rmx-layout-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        p = run_rmx(["config", "init", "--url", BASE, "--api-key-stdin", "--json"],
                    env_extra=env, stdin="k" * 20 + "\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        site = site_dir(home)
        self.assertTrue((site / "certs").is_dir(), "证书目录应挂在企业下")
        self.assertTrue((site / "users" / "default" / "secrets.dat").is_file())
        self.assertFalse((Path(home) / "users").exists(), "根目录不再直接放 users/")

    def test_instance_cache_shared_account_cache_isolated(self):
        home = tempfile.mkdtemp(prefix="rmx-split-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["meta", "statuses", "--refresh", "--json"], env_extra=env)
        run_rmx(["resolve", "project", "x", "--json"], env_extra=env)
        self.assertTrue(list((site_dir(home) / "cache").glob("cache-*-status.json")))
        self.assertTrue(list(udir(home, "cache").glob("cache-*-project.json")))


class TestMultiIdentity(unittest.TestCase):
    """一个 agent 替多人干活：凭据/缓存/个人规则/审计按身份分开存。"""

    def test_data_dirs_are_per_profile(self):
        home = tempfile.mkdtemp(prefix="rmx-multi-")
        self.assertEqual(udir(home, "cache"), site_dir(home) / "users" / "default" / "cache")
        env_a = {**online(), "REDMINE_SUITE_HOME": home}
        env_b = {**online(), "REDMINE_SUITE_HOME": home}
        p = run_rmx(["meta", "statuses", "--refresh", "--profile", "alice", "--json"], env_extra=env_a)
        self.assertEqual(p.returncode, 0, p.stderr)
        run_rmx(["resolve", "project", "随便一个名字", "--profile", "alice", "--json"],
                env_extra=env_a)     # 无论命中与否都会把项目缓存写到该用户目录
        run_rmx(["resolve", "project", "随便一个名字", "--profile", "bob", "--json"],
                env_extra=env_b)
        # 企业级枚举：一份，放企业目录
        self.assertTrue(list((site_dir(home) / "cache").glob("cache-*-status.json")))
        # 账号相关：各人一份
        self.assertTrue(list(udir(home, "cache", profile="alice").glob("cache-*-project.json")))
        self.assertTrue(list(udir(home, "cache", profile="bob").glob("cache-*-project.json")))
        # 账号级缓存不该跑到企业目录里去
        self.assertFalse(list((site_dir(home) / "cache").glob("cache-*-project.json")))
        # 两个身份各写自己的审计，且每行带 profile
        for name in ("alice", "bob"):
            log = udir(home, "audit.log", profile=name)
            self.assertTrue(log.is_file(), f"{name} 应有独立审计")
            entry = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(entry["profile"], name)
        # 根目录不该再落 cache/audit
        self.assertFalse((Path(home) / "audit.log").exists())

    def test_legacy_layout_is_migrated_with_backup(self):
        """2.17.x 的根目录布局 → users/default/，原件改名保留，绝不删。"""
        home = tempfile.mkdtemp(prefix="rmx-mig-")
        (Path(home) / "cache").mkdir()
        (Path(home) / "cache" / "cache-h-status.json").write_text('{"v":2,"ts":1,"items":[]}')
        (Path(home) / "rules.personal.json").write_text('{"limits":{"daily_hours":6}}')
        (Path(home) / "certs").mkdir()
        (Path(home) / "certs" / "client.pem").write_text("PEM")
        (Path(home) / "config.json").write_text(json.dumps({
            "profiles": {"default": {"url": BASE,
                                     "client_cert": str(Path(home) / "certs" / "client.pem")}}}))
        (Path(home) / "rules.json").write_text('{"limits":{"daily_hours":12}}')
        (Path(home) / "secrets.dat").write_text(json.dumps(
            {"profiles": {"default": {"alg": "plain-file-v1", "url": BASE,
                                      "api_key": "legacy-key-1234567890"}}}))
        (Path(home) / "audit.log").write_text('{"ts":"old","profile":null}\n')
        env = {"REDMINE_SUITE_HOME": home, "REDMINE_URL": "", "REDMINE_API_KEY": ""}
        p = run_rmx(["config", "show", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        d = udir(home)
        self.assertTrue((d / "secrets.dat").is_file())
        self.assertTrue((site_dir(home) / "cache" / "cache-h-status.json").is_file(),
                        "实例级枚举应上提到企业目录")
        self.assertTrue((d / "rules.personal.json").is_file())
        self.assertTrue((d / "audit.log").is_file())
        # 原件改名保留
        self.assertTrue((Path(home) / "secrets.dat.pre-2.19.bak").is_file())
        self.assertFalse((Path(home) / "secrets.dat").exists())
        self.assertTrue((Path(home) / ".migration-2.19.json").is_file())
        # 企业规则也归到企业目录
        self.assertTrue((site_dir(home) / "rules.json").is_file())
        self.assertFalse((Path(home) / "rules.json").exists())
        # 迁移后仍能读到 Key（末 4 位）
        self.assertTrue(parse_out(p)["data"]["api_key"].endswith("7890"))
        # 证书绝对路径必须跟着搬，否则 mTLS 下次直接找不到文件
        cfg = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["profiles"]["default"]["client_cert"],
                         str(site_dir(home) / "certs" / "client.pem"))
        self.assertTrue((site_dir(home) / "certs" / "client.pem").is_file())
        self.assertFalse((d / "certs").exists(), "证书应上提到企业目录，用户目录不留副本")

    def test_client_cert_password_survives_file_backend(self):
        """file 后端 2.17 丢了 client_cert_password，这里锁住往返。"""
        home = tempfile.mkdtemp(prefix="rmx-ccp-")
        old = os.environ.get("REDMINE_SUITE_HOME")
        os.environ["REDMINE_SUITE_HOME"] = home
        os.environ["REDMINE_URL"] = BASE
        try:
            from lib import secrets as seclib
            seclib.save_credential("default", BASE, "k" * 20,
                                   client_cert_password="pass-123")
            cred = seclib.load_credential("default")
            self.assertEqual(cred["client_cert_password"], "pass-123")
            self.assertEqual(cred["api_key"], "k" * 20)
            # 空串 = 显式清除
            seclib.save_credential("default", BASE, "k" * 20, client_cert_password="")
            self.assertNotIn("client_cert_password", seclib.load_credential("default"))
            self.assertTrue((udir(home, "secrets.dat", profile="default")).is_file())
        finally:
            if old is None:
                os.environ.pop("REDMINE_SUITE_HOME", None)
            else:
                os.environ["REDMINE_SUITE_HOME"] = old
            os.environ.pop("REDMINE_URL", None)


class TestLayoutEdgeCases(unittest.TestCase):
    """删身份、先离线后配网址：两条路径型漏洞。"""

    def test_config_rm_also_removes_vault_entry(self):
        """先删 config 再删凭据会算错目录 → 凭据留在磁盘上。这条锁住顺序。"""
        home = tempfile.mkdtemp(prefix="rmx-rm-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["config", "init", "--url", BASE, "--profile", "bob",
                 "--api-key-stdin", "--json"], env_extra=env, stdin="k" * 20 + "\n")
        vault = udir(home, "secrets.dat", profile="bob")
        self.assertIn("bob", json.loads(vault.read_text(encoding="utf-8"))["profiles"])
        p = run_rmx(["config", "rm", "--profile", "bob", "--json"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(parse_out(p)["data"]["credential_removed"])
        self.assertNotIn("bob", json.loads(vault.read_text(encoding="utf-8"))["profiles"])

    def test_offline_profile_reads_site_cache(self):
        """离线体检（不传 client）也要能看到企业目录里的枚举缓存。"""
        home = tempfile.mkdtemp(prefix="rmx-offline-")
        env = {**online(), "REDMINE_SUITE_HOME": home}
        run_rmx(["meta", "statuses", "--refresh", "--json"], env_extra=env)
        old = os.environ.get("REDMINE_SUITE_HOME")
        os.environ["REDMINE_SUITE_HOME"] = home
        os.environ["REDMINE_URL"] = BASE
        try:
            from lib import profile as profilelib
            st = profilelib.status(None)
        finally:
            os.environ.pop("REDMINE_URL", None)
            if old is None:
                os.environ.pop("REDMINE_SUITE_HOME", None)
            else:
                os.environ["REDMINE_SUITE_HOME"] = old
        self.assertGreaterEqual(st["counts"].get("status") or 0, 1)

    def test_offline_data_adopted_when_url_appears(self):
        """先 rules init --offline（没有网址）再配网址：数据必须搬进企业目录。"""
        home = tempfile.mkdtemp(prefix="rmx-unbound-")
        offline = {"REDMINE_SUITE_HOME": home, "REDMINE_URL": "", "REDMINE_API_KEY": ""}
        run_rmx(["rules", "init", "--offline", "--json"], env_extra=offline)
        unbound = Path(home) / "sites" / "_unbound" / "users" / "default"
        self.assertTrue((unbound / "rules.personal.json").is_file())
        # 配上网址后再跑一次，数据应搬过去
        run_rmx(["rules", "path", "--json"], env_extra={**online(), "REDMINE_SUITE_HOME": home})
        self.assertFalse(unbound.exists(), "_unbound 应被清理")
        self.assertTrue(udir(home, "rules.personal.json").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
