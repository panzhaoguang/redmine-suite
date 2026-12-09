#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安装器跨平台行为测试（不碰真实 skills 目录，全在临时目录）。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = str(ROOT / "dev" / "install.py")


def current_version() -> str:
    """动态读套件版本（SKILL.md 的 metadata.version），避免测试与版本号硬耦合。"""
    text = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    m = re.search(r'^\s*version:\s*["\']?([^"\'\s#]+)', text, re.M)
    if not m:
        raise RuntimeError("SKILL.md 缺 version")
    return m.group(1)


def run_installer(args, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run([sys.executable, INSTALLER, "--source-dir", str(ROOT)] + args,
                          capture_output=True, text=True, env=env, timeout=60)


class TestInstaller(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rmx-inst-")
        self.skills = str(Path(self.tmp) / "skills")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dry_run_writes_nothing(self):
        p = run_installer(["--skills-dir", self.skills, "--dry-run"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("[dry-run]", p.stdout)
        self.assertFalse((Path(self.skills) / "redmine-suite").exists())

    def test_json_preview_contract(self):
        p = run_installer(["--skills-dir", self.skills, "--json"])
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout)
        self.assertTrue(d["ok"])
        self.assertEqual(d["mode"], "preview")
        self.assertIn("version", d)
        self.assertFalse((Path(self.skills) / "redmine-suite").exists())

    def test_install_and_verify(self):
        p = run_installer(["--skills-dir", self.skills, "--yes"])
        self.assertEqual(p.returncode, 0, p.stderr)
        target = Path(self.skills) / "redmine-suite"
        self.assertTrue((target / "SKILL.md").is_file())
        self.assertTrue((target / "scripts" / "rmx.py").is_file())
        ver = [l for l in (target / "SKILL.md").read_text().splitlines()
               if l.strip().startswith("version:")][0]
        self.assertIn(current_version(), ver)
        # 排除项不应被复制：缓存、仓库元数据、测试目录
        self.assertFalse(list(target.rglob("__pycache__")))
        self.assertFalse((target / "tests").exists())
        self.assertFalse((target / ".git").exists())

    def test_backup_on_reinstall(self):
        run_installer(["--skills-dir", self.skills, "--yes"])
        target = Path(self.skills) / "redmine-suite"
        (target / "sentinel.txt").write_text("old")
        p = run_installer(["--skills-dir", self.skills, "--yes"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse((target / "sentinel.txt").exists())  # 已被新版替换
        backups = list((Path(self.skills) / "_backups").glob("redmine-suite-v*"))
        self.assertTrue(backups)
        self.assertTrue((backups[0] / "sentinel.txt").exists())  # 旧版在备份里

    def test_no_backup_flag(self):
        run_installer(["--skills-dir", self.skills, "--yes"])
        p = run_installer(["--skills-dir", self.skills, "--yes", "--no-backup"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse((Path(self.skills) / "_backups").exists())

    def test_uninstall(self):
        run_installer(["--skills-dir", self.skills, "--yes"])
        p = run_installer(["--skills-dir", self.skills, "--uninstall", "--yes"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse((Path(self.skills) / "redmine-suite").exists())
        # 幂等
        p2 = run_installer(["--skills-dir", self.skills, "--uninstall", "--yes"])
        self.assertEqual(p2.returncode, 0, p2.stderr)

    def test_env_skills_dir_override(self):
        env = {"CODEBUDDY_SKILLS_DIR": self.skills}
        p = run_installer(["--yes"], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((Path(self.skills) / "redmine-suite").is_dir())


if __name__ == "__main__":
    unittest.main(verbosity=2)
