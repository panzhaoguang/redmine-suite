# -*- coding: utf-8 -*-
"""一次性迁移：2.17.x 的「根目录单套数据」→ 2.18 的「users/<profile>/ 每人一套」。

为什么迁移：
  多身份共用一台机时，凭据、缓存、个人规则、审计日志必须按人分开，
  否则 A 跑过一次，B 就会读到 A 的可见集合（角色/已存查询/工作流观测）。

迁移口径（保守）：
  1. 只处理 default 身份（旧布局里只有它）；
  2. 复制，不移动；复制后**验证凭据还能解密**，验证通过才把旧文件改名成
     `<名字>.pre-2.18.bak` 保留，永不删除；
  3. 验证失败就撤销复制，继续用旧路径（`config.profile_file` 会回落），并告警；
  4. 写标记 `users/.migration-2.18.json`，之后不再重复执行。
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

from . import config

MARKER_NAME = ".migration-2.18.json"
BACKUP_SUFFIX = ".pre-2.18.bak"

LEGACY_FILES = ("secrets.dat", "rules.personal.json", "audit.log", "audit.log.1")
LEGACY_DIRS = ("cache", "certs")


def _marker() -> Path:
    return config.users_root() / MARKER_NAME


def _done() -> bool:
    return _marker().is_file()


def _mark_done(items: list[str], status: str) -> None:
    try:
        config.users_root().mkdir(parents=True, exist_ok=True)
        data = {"migrated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "status": status, "items": items}
        _marker().write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    except OSError:
        pass


def _verify_secret(profile: str) -> bool:
    """复制出来的凭据必须还能读出来（file 后端能拿到 key，DPAPI/Keychain 能解密）。"""
    from . import secrets
    try:
        cred = secrets.load_credential(profile)
    except Exception:
        return False
    return bool(cred and cred.get("api_key"))


def maybe_migrate(profile: str) -> None:
    if profile != "default" or _done():
        return
    root = config.home_dir()
    files = [n for n in LEGACY_FILES if (root / n).exists()]
    dirs = [n for n in LEGACY_DIRS if (root / n).is_dir()]
    if not files and not dirs:
        _mark_done([], "nothing_to_migrate")
        return

    dest = config.profile_dir(profile)
    copied: list[str] = []
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for name in files:
            shutil.copy2(root / name, dest / name)
            copied.append(name)
        for name in dirs:
            target = dest / name
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(root / name, target)
            copied.append(name + "/")
    except OSError as e:
        _rollback(dest, copied)
        print(f"警告: 迁移复制失败，继续使用旧目录: {e}", file=sys.stderr)
        return

    if "secrets.dat" in copied and not _verify_secret(profile):
        _rollback(dest, copied)
        print("警告: 迁移后的凭据无法解密，已撤回并继续使用旧位置"
              f"（{root / 'secrets.dat'}）。请检查 Key 是否有效。", file=sys.stderr)
        return

    _rewrite_config_paths(root, dest)

    # 改名保留原件（不删），失败也不影响新目录使用
    for name in files:
        try:
            (root / name).rename(root / (name + BACKUP_SUFFIX))
        except OSError:
            pass
    for name in dirs:
        try:
            (root / name).rename(root / (name + BACKUP_SUFFIX))
        except OSError:
            pass

    _mark_done(copied, "migrated")
    print(f"提示: 已把 default 的数据迁移到 {dest}，原文件保留为 *{BACKUP_SUFFIX}",
          file=sys.stderr)


def _rewrite_config_paths(root: Path, dest: Path) -> None:
    """config.json 里的 client_cert / client_key / ca_bundle 是绝对路径。

    certs/ 搬进 users/default/ 后，旧路径会失效（原件还会被改名），必须在
    迁移时一起改写，否则下次 mTLS 请求直接找不到证书。
    """
    cfg_path = root / config.CONFIG_FILE
    if not cfg_path.is_file():
        return
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    certs_old = str(root / config.CERTS_DIR)
    certs_new = str(dest / config.CERTS_DIR)
    changed = False
    for prof in (data.get("profiles") or {}).values():
        if not isinstance(prof, dict):
            continue
        for key in ("client_cert", "client_key", "ca_bundle"):
            val = prof.get(key)
            if isinstance(val, str) and val.startswith(certs_old):
                prof[key] = certs_new + val[len(certs_old):]
                changed = True
    if changed:
        try:
            cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                encoding="utf-8")
        except OSError:
            pass


def _rollback(dest: Path, copied: list[str]) -> None:
    for name in copied:
        target = dest / name.rstrip("/")
        try:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink()
        except OSError:
            pass
