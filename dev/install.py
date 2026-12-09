#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""redmine-suite 跨平台安装器（Windows / Linux / macOS，纯 Python 标准库）。

默认把当前目录所在套件安装到探测到的 skills 目录；可用 --skills-dir 覆盖。
支持：--dry-run 预览、--yes 非交互确认、--uninstall 卸载、--no-backup 跳过备份。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import sys
from pathlib import Path

NAME = "redmine-suite"
MIN_PY = (3, 9)
IGNORE = shutil.ignore_patterns(
    "__pycache__", "*.pyc", "*.pyo", ".DS_Store", "Thumbs.db",
    "_mock_state.json", ".rmx-import-state.json", "certs", "_backups",
    ".git", ".gitignore", "tests",
)


def say(msg: str) -> None:
    print(f"[redmine-suite] {msg}", flush=True)


def find_python() -> str | None:
    for c in ("py", "python3", "python"):
        p = shutil.which(c)
        if p:
            return c
    return None


def check_python() -> tuple[str, str]:
    """返回 (命令, 版本)。不满足最低版本则抛 SystemExit。"""
    py = find_python()
    if not py:
        raise SystemExit("[redmine-suite] 错误: 未找到 Python（需 3.9+）")
    # Windows 的 py 启动器需 -3 指定版本
    cmd = [py, "-3", "-c"] if py == "py" else [py, "-c"]
    import subprocess
    r = subprocess.run(cmd + ["import sys; print(sys.version.split()[0])"],
                       capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        raise SystemExit(f"[redmine-suite] 错误: Python 不可用（{r.stderr.strip()}）")
    ver = r.stdout.strip()
    try:
        parts = tuple(int(x) for x in ver.split(".")[:2])
    except ValueError:
        parts = (0, 0)
    if parts < MIN_PY:
        raise SystemExit(f"[redmine-suite] 错误: Python {ver} 版本过低（需 3.9+）")
    return py, ver


def detect_skills_dir() -> Path:
    """按优先级探测 skills 目录：环境变量 > 各宿主约定目录。

    通用变量优先（REDMINE_SKILLS_DIR / CODEBUDDY_SKILLS_DIR），
    再依次探测 ~/.claude、~/.codebuddy、~/.workbuddy、~/.config/agent/skills；
    都不存在时创建 ~/.claude/skills（最通用的 Agent 约定）。
    """
    for var in ("REDMINE_SKILLS_DIR", "CODEBUDDY_SKILLS_DIR"):
        env = os.environ.get(var)
        if env:
            return Path(env).expanduser()
    home = Path.home()
    candidates = [
        home / ".claude" / "skills",
        home / ".codebuddy" / "skills",
        home / ".workbuddy" / "skills",
        home / ".config" / "agent" / "skills",
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[0]


def read_version(src: Path) -> str:
    """读套件版本号：优先 _meta.json（技能规范要求 frontmatter 只留 name/description），
    回退到 SKILL.md 的 version:/metadata.version。"""
    skill_md = src / "SKILL.md"
    if not skill_md.is_file():
        raise SystemExit(f"[redmine-suite] 错误: 源目录不像套件（缺 SKILL.md）: {src}")
    meta = src / "_meta.json"
    if meta.is_file():
        try:
            return str(json.loads(meta.read_text(encoding="utf-8")).get("version") or "unknown")
        except (json.JSONDecodeError, OSError):
            pass
    text = skill_md.read_text(encoding="utf-8")
    m = re.search(r'^\s*version:\s*["\']?([^"\'\s#]+)', text, re.M)
    return m.group(1) if m else "unknown"


def make_backup(target: Path, skills: Path, new_version: str, yes: bool) -> Path | None:
    """备份现有安装。备份名用「目标里的旧版本」，与新版本无关。"""
    if not target.exists():
        return None
    old_version = read_version(target) if (target / "SKILL.md").is_file() else "unknown"
    import time
    stamp = time.strftime("%Y%m%d%H%M%S")
    backups = skills / "_backups"
    backup = backups / f"{NAME}-v{old_version}-{stamp}"
    backups.mkdir(parents=True, exist_ok=True)
    if backup.exists():
        raise SystemExit(f"[redmine-suite] 错误: 备份目标已存在: {backup}")
    say(f"备份旧套件（v{old_version}）→ {backup}")
    shutil.move(str(target), str(backup))
    return backup


def rollback(target: Path, backup: Path | None) -> None:
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    if backup and backup.exists():
        shutil.move(str(backup), str(target))
        say(f"已从备份回滚: {target}")


def do_install(src: Path, skills: Path, args) -> int:
    py, ver = check_python()
    say(f"Python: {py} ({ver}); 平台: {platform.system()} {platform.machine()}")
    version = read_version(src)
    target = skills / NAME
    say(f"源: {src} (v{version})")
    say(f"目标: {target}")
    if args.dry_run:
        say("[dry-run] 预览模式，不写任何文件")
        if target.exists():
            say(f"[dry-run] 将备份现有目录并复制到: {target}")
        else:
            say(f"[dry-run] 将新建目录: {target}")
        say("[dry-run] 将排除: " + ", ".join(["__pycache__", "*.pyc", "certs", "_backups", "..."]))
        return 0

    if target.exists() and not args.yes and sys.stdin.isatty():
        ans = input(f"目标已存在，将备份并覆盖。继续? 输入 yes: ").strip().lower()
        if ans != "yes":
            say("已取消")
            return 0
    backup = make_backup(target, skills, version, args.yes) if not args.no_backup else None

    # 先复制到临时目录再原子改名，避免半安装状态
    tmp = skills / f".{NAME}.installing"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        skills.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, tmp, ignore=IGNORE)
        # 完整性校验
        required = ["SKILL.md", "scripts/rmx.py", "scripts/lib/client.py", "references/cli-recipes.md"]
        missing = [r for r in required if not (tmp / r).is_file()]
        if missing:
            raise SystemExit(f"[redmine-suite] 错误: 复制后校验失败，缺文件: {missing}")
        if tmp.exists():
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            shutil.move(str(tmp), str(target))
    except SystemExit:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        rollback(target, backup)
        raise
    except Exception as e:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        rollback(target, backup)
        raise SystemExit(f"[redmine-suite] 安装失败，已回滚: {e}")

    say(f"已安装 v{version} → {target}")
    if backup:
        say(f"旧版备份: {backup}")
    say("下一步: 重启 Agent 会话 → rmx doctor 自检（未配置会给出 config init 的命令）")
    return 0


def do_uninstall(skills: Path, args) -> int:
    target = skills / NAME
    if not target.exists():
        say(f"未安装，无需卸载: {target}")
        return 0
    if not args.yes and sys.stdin.isatty():
        ans = input(f"将删除 {target}（用户数据 ~/.redmine-suite 不受影响）。继续? 输入 yes: ").strip().lower()
        if ans != "yes":
            say("已取消")
            return 0
    if args.dry_run:
        say(f"[dry-run] 将删除: {target}")
        return 0
    shutil.rmtree(target, ignore_errors=True)
    say(f"已卸载: {target}")
    say("如需同时清除凭据/偏好，手动删除用户目录下的 .redmine-suite（或 %LOCALAPPDATA%\\redmine-suite）")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="redmine-suite 跨平台安装器")
    p.add_argument("--source-dir", default=str(Path(__file__).resolve().parent.parent),
                   help="套件源目录（默认脚本所在目录）")
    p.add_argument("--skills-dir", default=None,
                   help="skills 安装目录（默认探测 ~/.claude、~/.codebuddy、~/.workbuddy 下的 skills）")
    p.add_argument("--dry-run", action="store_true", help="预览，不写文件")
    p.add_argument("--yes", action="store_true", help="非交互确认")
    p.add_argument("--no-backup", action="store_true", help="不备份旧版（默认备份）")
    p.add_argument("--uninstall", action="store_true", help="卸载")
    p.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 契约")
    args = p.parse_args(argv)

    src = Path(args.source_dir).expanduser().resolve()
    if not src.is_dir():
        raise SystemExit(f"[redmine-suite] 错误: 源目录不存在: {src}")
    skills = Path(args.skills_dir).expanduser().resolve() if args.skills_dir else detect_skills_dir()
    if args.as_json:
        result = {"ok": True, "mode": "preview",
                  "action": "uninstall" if args.uninstall else "install",
                  "source": str(src), "skills_dir": str(skills),
                  "target": str(skills / NAME), "version": read_version(src),
                  "dry_run": args.dry_run, "platform": platform.system(),
                  "hint": "此模式仅输出安装计划；实际执行请用文本模式（去掉 --json）"}
        print(json.dumps(result, ensure_ascii=False))
        return 0  # JSON 模式仅预览元数据，实际安装请用文本模式
    if args.uninstall:
        return do_uninstall(skills, args)
    return do_install(src, skills, args)


if __name__ == "__main__":
    sys.exit(main())
