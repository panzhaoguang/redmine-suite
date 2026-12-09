#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""redmine-suite v1.5.0 配置简化验证集（纯标准库，可一键跑）。

真跑范围：
  1. sanitize_api_key 单元断言（控制字符 / 合法 Key / 空 / 非 hex）
  2. config init / config update --api-key-stdin 端到端清洗（隔离 HOME）
  3. RC2 老算法 p12 自动回退 -legacy；普通 p12 不回退
  4. mtls 命令 dry-run / --yes / 缺 --yes 三态门禁
  5. setup 非交互引导给出 mtls_cmd

隔离：全程 REDMINE_SUITE_HOME 指向临时目录，不读写用户真实配置。
夹具：用本机 openssl 现场生成自签证书与 p12，不引入外部素材。

运行: py -3 tests/test_mtls_simplify.py
退出码 0 = 全部通过；非 0 = 有断言失败（任一失败整体非零）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[2]
RMX = SKILL_DIR / "scripts" / "rmx.py"
PY = sys.executable


def openssl_env() -> dict:
    """复用生产代码的 provider 路径推导，顺便验证它在本机确实可用。"""
    return load_cmd_config()._openssl_env()


def _load(name: str, rel: str):
    """按文件路径加载内部模块（2.13.2 起实现分布到 lib/cli.py 与 cmd/*）。"""
    if str(SKILL_DIR / "scripts") not in sys.path:
        sys.path.insert(0, str(SKILL_DIR / "scripts"))
    spec = importlib.util.spec_from_file_location(name, SKILL_DIR / "scripts" / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_lib_cli():
    return _load("rmx_lib_cli", "lib/cli.py")


def load_cmd_config():
    return _load("rmx_cmd_config", "cmd/config.py")


class Fixture:
    """临时目录 + 现场生成的 p12 夹具。"""

    @classmethod
    def setUp(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="rmx-test-")
        cls.root = Path(cls.tmp.name)
        cls.home = cls.root / "home"
        cls.home.mkdir()
        cls.env = openssl_env()
        cls.env["REDMINE_SUITE_HOME"] = str(cls.home)
        cls.env.pop("REDMINE_URL", None)
        cls.env.pop("REDMINE_API_KEY", None)
        cls.env.pop("REDMINE_PROFILE", None)
        cls.env.pop("REDMINE_CLIENT_CERT", None)

        key, crt = cls.root / "k.pem", cls.root / "c.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key),
             "-out", str(crt), "-days", "30", "-nodes", "-subj", "/CN=rmx-test-client"],
            env=cls.env, check=True, capture_output=True)
        cls.rc2 = cls.root / "client-rc2.p12"
        subprocess.run(
            ["openssl", "pkcs12", "-export", "-legacy", "-inkey", str(key), "-in", str(crt),
             "-out", str(cls.rc2), "-passout", "pass:",
             "-keypbe", "PBE-SHA1-RC2-40", "-certpbe", "PBE-SHA1-RC2-40"],
            env=cls.env, check=True, capture_output=True)
        cls.normal = cls.root / "client-aes.p12"
        subprocess.run(
            ["openssl", "pkcs12", "-export", "-inkey", str(key), "-in", str(crt),
             "-out", str(cls.normal), "-passout", "pass:"],
            env=cls.env, check=True, capture_output=True)

    @classmethod
    def tearDown(cls):
        cls.tmp.cleanup()

    @classmethod
    def cli(cls, *argv: str, stdin: bytes | None = None):
        proc = subprocess.run([PY, str(RMX), *argv], env=cls.env, input=stdin,
                              capture_output=True, timeout=120)
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        try:
            payload = json.loads(out or err)
        except json.JSONDecodeError:
            payload = {"_raw_out": out[:400], "_raw_err": err[:400]}
        return proc.returncode, payload, err


class TestKeySanitizer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib_cli = load_lib_cli()

    def test_01_ctrl_v_prefix_removed(self):
        clean, info = load_lib_cli().sanitize_api_key("\x16" + "a" * 40)
        self.assertEqual(clean, "a" * 40)
        self.assertEqual(info["removed_control_chars"], 1)
        self.assertTrue(info["is_40hex"])

    def test_02_legal_key_unchanged(self):
        key = "0123456789abcdef" * 2 + "01234567"
        clean, info = load_lib_cli().sanitize_api_key(key)
        self.assertEqual(clean, key)
        self.assertEqual(info["removed_control_chars"], 0)
        self.assertTrue(info["is_40hex"])

    def test_03_surrounding_whitespace(self):
        clean, info = load_lib_cli().sanitize_api_key("  " + "A" * 40 + "\r\n")
        self.assertEqual(clean, "A" * 40)
        self.assertEqual(info["removed_control_chars"], 0)

    def test_04_only_control_chars(self):
        clean, info = load_lib_cli().sanitize_api_key("\x16\x00\x7f")
        self.assertEqual(clean, "")
        self.assertEqual(info["removed_control_chars"], 3)
        self.assertFalse(info["is_40hex"])

    def test_05_empty(self):
        clean, info = load_lib_cli().sanitize_api_key("")
        self.assertEqual(clean, "")
        self.assertFalse(info["is_40hex"])

    def test_06_printable_nonhex_not_deleted(self):
        clean, info = load_lib_cli().sanitize_api_key("g" * 40)
        self.assertEqual(clean, "g" * 40)
        self.assertEqual(info["removed_control_chars"], 0)
        self.assertFalse(info["is_40hex"])


class TestConfigKeyCleaning(unittest.TestCase):
    """config init / update 的 stdin 通道真跑清洗（URL 指向本地不可达端口，避免外联）。"""

    @classmethod
    def setUpClass(cls):
        Fixture.setUp()
        cls.url = "http://127.0.0.1:1/redmine"

    @classmethod
    def tearDownClass(cls):
        Fixture.tearDown()

    def test_07_config_init_reports_sanitized(self):
        code, payload, _ = Fixture.cli(
            "config", "init", "--url", self.url, "--api-key-stdin",
            stdin=("\x16" + "a" * 40 + "\n").encode())
        self.assertEqual(code, 0, payload)
        data = payload.get("data", {})
        self.assertEqual(data.get("key_sanitized", {}).get("removed_control_chars"), 1)
        self.assertEqual(data.get("key_sanitized", {}).get("length_after"), 40)

    def test_08_config_show_matches(self):
        code, payload, _ = Fixture.cli("config", "show", "--show-source")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["data"]["api_key"], "***aaaa")

    def test_09_config_update_reports_sanitized(self):
        code, payload, _ = Fixture.cli(
            "config", "update", "--api-key-stdin",
            stdin=("\x16" + "b" * 40 + "\n").encode())
        self.assertEqual(code, 0, payload)
        data = payload.get("data", {})
        self.assertEqual(data.get("key_sanitized", {}).get("removed_control_chars"), 1)
        self.assertEqual(data.get("changed", {}).get("api_key"), "***bbbb")


class TestP12AutoLegacy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Fixture.setUp()

    @classmethod
    def tearDownClass(cls):
        Fixture.tearDown()

    def test_10_rc2_p12_auto_legacy_no_flag(self):
        out = Fixture.root / "out-rc2.pem"
        diag = load_cmd_config().convert_p12(Fixture.rc2, out)
        self.assertTrue(diag["legacy"], diag)
        self.assertEqual(diag["attempts"], 2, diag)
        self.assertTrue(out.is_file())
        text = out.read_text(encoding="utf-8", errors="replace")
        self.assertIn("BEGIN CERTIFICATE", text)
        self.assertIn("PRIVATE KEY", text)
        ssl.create_default_context().load_cert_chain(certfile=str(out))

    def test_11_normal_p12_no_legacy(self):
        out = Fixture.root / "out-aes.pem"
        diag = load_cmd_config().convert_p12(Fixture.normal, out)
        self.assertFalse(diag["legacy"], diag)
        self.assertEqual(diag["attempts"], 1, diag)
        ssl.create_default_context().load_cert_chain(certfile=str(out))

    def test_12_cert_from_p12_cli_without_legacy(self):
        code, payload, err = Fixture.cli("cert", "from-p12", str(Fixture.rc2))
        self.assertEqual(code, 0, (payload, err))
        self.assertTrue(payload["data"]["legacy_used"])
        self.assertTrue(payload["data"]["loadable_by_ssl"])


class TestMtlsCommand(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Fixture.setUp()

    @classmethod
    def tearDownClass(cls):
        Fixture.tearDown()

    def test_13_dry_run_writes_nothing(self):
        code, payload, err = Fixture.cli("mtls", str(Fixture.rc2), "--dry-run")
        self.assertEqual(code, 0, (payload, err))
        self.assertTrue(payload["data"]["dry_run"])
        self.assertFalse((Fixture.home / "config.json").exists())
        self.assertFalse((Fixture.home / "certs" / "client.pem").exists())

    def test_14_missing_yes_blocked(self):
        code, payload, err = Fixture.cli("mtls", str(Fixture.rc2), "--profile", "gate")
        self.assertEqual(code, 10, (payload, err))
        self.assertEqual(payload.get("error", {}).get("code"), "CONFIRM_REQUIRED")
        self.assertFalse((Fixture.home / "certs" / "client.pem").exists())

    def test_15_yes_attaches_and_skips_verify(self):
        code, payload, err = Fixture.cli(
            "mtls", str(Fixture.rc2), "--profile", "primary", "--yes")
        self.assertEqual(code, 0, (payload, err))
        data = payload["data"]
        self.assertTrue(data["attached"])
        self.assertTrue(data["legacy_used"])
        self.assertTrue(data["loadable_by_ssl"])
        self.assertIn("skipped", data["verified"])
        cfg = json.loads((Fixture.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["profiles"]["primary"]["client_cert"], data["pem"])
        self.assertTrue(Path(data["pem"]).is_file())


class TestSetupGuide(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Fixture.setUp()

    @classmethod
    def tearDownClass(cls):
        Fixture.tearDown()

    def test_16_agent_guide_has_mtls_cmd(self):
        code, payload, err = Fixture.cli("setup")
        self.assertEqual(code, 0, (payload, err))
        self.assertEqual(payload["data"]["status"], "needs_config")
        guide = payload["data"]["agent_guide"]
        self.assertIn("mtls", guide["mtls_cmd"])
        self.assertTrue(any(s.get("field") == "p12" for s in guide["collect"]))
        self.assertIn("Ctrl+V", guide["key_hint"])


def main() -> int:
    if not RMX.is_file():
        print(f"FAIL: 找不到 rmx.py: {RMX}")
        return 1
    if not shutil.which("openssl"):
        print("FAIL: 本机没有 openssl，无法生成 p12 夹具")
        return 1
    suite = unittest.TestSuite()
    loader = unittest.TestLoader()
    for cls in (TestKeySanitizer, TestConfigKeyCleaning, TestP12AutoLegacy,
                TestMtlsCommand, TestSetupGuide):
        suite.addTests(loader.loadTestsFromTestCase(cls))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    total = result.testsRun
    failed = len(result.failures) + len(result.errors)
    print(f"\n验证集: 断言/用例 {total} 个 · 通过 {total - failed} · 失败 {failed}")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
