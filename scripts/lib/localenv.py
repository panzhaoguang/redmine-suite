# -*- coding: utf-8 -*-
"""本机路径覆盖：技能目录下的 .local.env（不提交、不打包）。

只认 KEY=VALUE，不执行任何代码。当前只支持 REDMINE_SUITE_HOME。
优先级：进程环境变量 > .local.env > 平台默认。
首次运行（且环境变量未指定）时按平台默认值生成一份，用户可直接修改。
"""
from __future__ import annotations

import os
from pathlib import Path

FILE_NAME = ".local.env"
KEY = "REDMINE_SUITE_HOME"
PATH_ENV = "REDMINE_LOCAL_ENV"      # 仅测试/特殊安装用：换一份文件


def _skill_root() -> Path:
    # scripts/lib/localenv.py -> 仓库根
    return Path(__file__).resolve().parents[2]


def env_path() -> Path:
    override = os.environ.get(PATH_ENV)
    if override:
        return Path(override).expanduser()
    return _skill_root() / FILE_NAME


def platform_default() -> Path:
    """不含环境变量影响的本机默认数据目录。"""
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "redmine-suite"
    return Path.home() / ".redmine-suite"


def read() -> dict:
    """解析 .local.env；坏行忽略，不做变量展开。"""
    out: dict = {}
    try:
        text = env_path().read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip("'\"")
        if k:
            out[k] = os.path.expanduser(v)
    return out


def configured_home():
    """文件里写的数据目录（没有就 None）。"""
    return read().get(KEY) or None


def ensure() -> Path | None:
    """缺文件就按平台默认生成；已有文件或环境变量已指定时不动。"""
    path = env_path()
    if path.exists():
        return path
    if os.environ.get(KEY):
        return None          # 环境变量已给出，没必要落盘
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            "# 本机数据目录：不提交、不打包；首次运行自动生成，可直接修改。\n"
            f"# 优先级：环境变量 {KEY} > 本文件 > 平台默认。\n"
            f"{KEY}={platform_default()}\n",
            encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return None          # 只读安装：静默跳过，行为等同以前
    return path


def apply() -> None:
    """把文件里的值补进进程环境（不覆盖已有变量），并确认目录可建。"""
    ensure()
    if os.environ.get(KEY):
        return
    value = configured_home()
    if not value:
        return
    target = Path(value).expanduser()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        from .errors import EXIT_USAGE, RedmineError
        raise RedmineError(
            "HOME_UNWRITABLE", f".local.env 指定的数据目录不可用: {target}",
            hint=f"改 {env_path()} 里的 {KEY}，或删掉该文件让它按平台默认重新生成",
            exit_code=EXIT_USAGE)
    os.environ[KEY] = str(target)
