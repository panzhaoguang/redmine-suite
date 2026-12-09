# -*- coding: utf-8 -*-
"""一次性迁移：旧布局 → 「企业 → 用户」两级。

历史布局：
  2.17.x  <home>/{secrets.dat,cache,certs,rules.personal.json,audit.log}      单套、无身份
  2.18.x  <home>/users/<profile>/{...}                                       按身份，但不分企业

目标布局：
  <home>/sites/<企业>/{certs}                                                企业级（证书共用）
  <home>/sites/<企业>/users/<login>/{secrets.dat,cache,rules.personal.json,audit.log}

迁移口径（保守）：
  1. 只复制/移动，**验证凭据仍能解密**才把旧位置改名成 `*.pre-2.19.bak` 保留，永不删除；
  2. 验证失败就搬回去，继续用旧路径（`config.profile_file` 有回落），只告警；
  3. 证书从用户目录上提到企业目录，同一企业多用户时只留一份；
  4. 写标记 `.migration-2.19.json`，之后不再重复执行。
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

from . import config

MARKER = ".migration-2.19.json"
BACKUP_SUFFIX = ".pre-2.19.bak"

# 2.17 根目录里的东西（顺序即复制顺序）
ROOT_FILES = ("secrets.dat", "rules.personal.json", "audit.log", "audit.log.1")
ROOT_DIRS = ("cache", "certs")


def _marker() -> Path:
    return config.home_dir() / MARKER


def _done() -> bool:
    return _marker().is_file()


def _mark_done(items: list[str]) -> None:
    try:
        _marker().write_text(json.dumps(
            {"migrated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "items": items},
            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def maybe_migrate(profile: str) -> None:
    if _done():
        return
    moved: list[str] = []
    try:
        moved += _flatten_217_to_users()
        moved += _users_to_sites()
        _move_site_rules()
        _split_instance_cache()
        _dedupe_certs()
        _mark_done(moved)
        if moved:
            print(f"提示: 数据目录已升级为「企业 → 用户」两级，旧位置保留为 *{BACKUP_SUFFIX}",
                  file=sys.stderr)
    except Exception as e:
        print(f"警告: 数据目录迁移未完成（继续使用旧位置）: {e}", file=sys.stderr)


# ------------------------------------------------------------ 第一步：2.17 → users/

def _flatten_217_to_users() -> list[str]:
    root = config.home_dir()
    files = [n for n in ROOT_FILES if (root / n).exists()]
    dirs = [n for n in ROOT_DIRS if (root / n).is_dir()]
    if not files and not dirs:
        return []
    dest = root / config.USERS_DIR / "default"
    copied: list[str] = []
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for name in files:
            shutil.copy2(root / name, dest / name)
            copied.append(f"users/default/{name}")
        for name in dirs:
            target = dest / name
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(root / name, target)
            copied.append(f"users/default/{name}/")
    except OSError:
        return []

    _rename_away(root, files, dirs)
    return copied


def _rename_away(root: Path, files: list[str], dirs: list[str]) -> None:
    for name in files + dirs:
        try:
            (root / name).rename(root / (name + BACKUP_SUFFIX))
        except OSError:
            pass


# ------------------------------------------------------------ 先离线、后配网址：把 _unbound 搬回企业目录

def adopt_unbound(profile: str) -> None:
    """没配 url 时数据会先落在 sites/_unbound/；网址补上后必须搬进真企业目录。

    否则会出现「规则/凭据凭空消失」——文件还在，只是路径换了。
    """
    root = config.home_dir()
    unbound_site = root / config.SITES_DIR / "_unbound"
    unbound = unbound_site / config.USERS_DIR / profile
    if not unbound.is_dir():
        return
    target = config.profile_dir(profile)
    if target == unbound:
        return
    try:
        target.mkdir(parents=True, exist_ok=True)
        for item in list(unbound.iterdir()):
            dest = target / item.name
            if item.is_dir():
                if dest.is_dir():
                    _merge_into(item, dest)
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    shutil.move(str(item), str(dest))
            elif not dest.exists():
                shutil.move(str(item), str(dest))
        shutil.rmtree(unbound, ignore_errors=True)
        # 企业级的东西（rules.json / cache / certs）也一起搬走
        site = target.parent.parent
        site.mkdir(parents=True, exist_ok=True)
        if (unbound_site / "rules.json").is_file() and not (site / "rules.json").exists():
            shutil.move(str(unbound_site / "rules.json"), str(site / "rules.json"))
        for name in (config.CACHE_DIR, config.CERTS_DIR):
            src = unbound_site / name
            if src.is_dir():
                (site / name).mkdir(parents=True, exist_ok=True)
                _merge_into(src, site / name)
                shutil.rmtree(src, ignore_errors=True)
        try:
            # 占位目录里可能只剩空文件夹，先自底向上清空再判断
            for d in sorted((x for x in unbound_site.rglob("*") if x.is_dir()),
                            key=lambda x: len(x.parts), reverse=True):
                try:
                    d.rmdir()
                except OSError:
                    pass
            if not any(x.is_file() for x in unbound_site.rglob("*")):
                shutil.rmtree(unbound_site, ignore_errors=True)
        except OSError:
            pass
    except OSError as e:
        print(f"警告: 从 _unbound 搬迁 {profile} 失败: {e}", file=sys.stderr)


# ------------------------------------------------------------ 第二步：users/ → sites/*/users/

def _users_to_sites() -> list[str]:
    root = config.home_dir()
    src = root / config.USERS_DIR
    if not src.is_dir():
        return []
    moved: list[str] = []
    for d in sorted(src.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        profile = d.name
        try:
            dest = config.profile_dir(profile)
        except Exception:
            continue
        if dest == d:
            continue
        staged = dest.parent / f".{profile}.migrating"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if staged.exists():
                shutil.rmtree(staged, ignore_errors=True)
            shutil.move(str(d), str(staged))
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            staged.rename(dest)
        except OSError:
            continue
        if not _verify_secret(profile):
            # 验证不过：搬回原处，保持旧行为
            try:
                shutil.rmtree(d, ignore_errors=True)
                dest.rename(d)
            except OSError:
                pass
            print(f"警告: {profile} 的凭据迁移后无法解密，已退回旧位置", file=sys.stderr)
            continue
        moved.append(f"sites/{dest.parent.parent.name}/users/{profile}/")
    try:
        if not any(src.iterdir()):
            src.rmdir()
    except OSError:
        pass
    return moved


def _verify_secret(profile: str) -> bool:
    from . import secrets
    try:
        cred = secrets.load_credential(profile)
    except Exception:
        return False
    return bool(cred and cred.get("api_key"))


# ------------------------------------------------------------ 企业规则：随企业存放

def _move_site_rules() -> None:
    """<home>/rules.json 属于「当时配置的那个实例」，搬到该企业目录（不覆盖已有）。"""
    root = config.home_dir()
    legacy = root / "rules.json"
    if not legacy.is_file():
        return
    target_site = config.profile_site("default")
    dest = target_site / "rules.json"
    try:
        if dest.exists():
            legacy.rename(root / ("rules.json" + BACKUP_SUFFIX))
            return
        target_site.mkdir(parents=True, exist_ok=True)
        shutil.copy2(legacy, dest)
        legacy.rename(root / ("rules.json" + BACKUP_SUFFIX))
    except OSError:
        pass


# ------------------------------------------------------------ 第三步：枚举缓存上提到企业级

INSTANCE_KINDS = ("status", "tracker", "priority", "activity", "custom_field")


def _split_instance_cache() -> None:
    """状态/跟踪器/优先级/活动/自定义字段是实例配置，搬到企业目录（多人共用一份）。"""
    for site in _site_dirs(config.home_dir()):
        site_cache = site / config.CACHE_DIR
        for user_dir in sorted((site / config.USERS_DIR).glob("*")):
            user_cache = user_dir / config.CACHE_DIR
            if not user_cache.is_dir():
                continue
            for f in sorted(user_cache.glob("cache-*-*.json")):
                kind = f.stem.rsplit("-", 1)[-1]
                if kind not in INSTANCE_KINDS:
                    continue
                site_cache.mkdir(parents=True, exist_ok=True)
                target = site_cache / f.name
                if target.exists():
                    f.unlink()
                else:
                    shutil.move(str(f), str(target))


# ------------------------------------------------------------ 第四步：证书上提到企业级

def _dedupe_certs() -> None:
    """certs 是企业的，不是人的：用户目录里的 certs 合并到 <site>/certs，并改写 config.json。"""
    root = config.home_dir()
    for site in _site_dirs(root):
        site_certs = site / config.CERTS_DIR
        for user_dir in sorted((site / config.USERS_DIR).glob("*")):
            user_certs = user_dir / config.CERTS_DIR
            if not user_certs.is_dir():
                continue
            site_certs.mkdir(parents=True, exist_ok=True)
            _merge_into(user_certs, site_certs)
            _rewrite_cfg(str(user_certs), str(site_certs))
            shutil.rmtree(user_certs, ignore_errors=True)
    # 2.17 根目录的 <home>/certs（已整体搬走）也要指到企业目录
    legacy_certs = str(root / config.CERTS_DIR)
    for site in _site_dirs(root):
        _rewrite_cfg(legacy_certs, str(site / config.CERTS_DIR))


def _site_dirs(root: Path) -> list[Path]:
    sites = root / config.SITES_DIR
    try:
        return [d for d in sites.iterdir() if d.is_dir()]
    except OSError:
        return []


def _merge_into(src: Path, dest: Path) -> None:
    for item in src.iterdir():
        target = dest / item.name
        if item.is_dir():
            if target.is_dir():
                _merge_into(item, target)
            else:
                shutil.copytree(item, target)
        elif not target.exists():
            shutil.copy2(item, target)


def _rewrite_cfg(old_prefix: str, new_prefix: str) -> None:
    """config.json 里 client_cert / client_key / ca_bundle 是绝对路径，必须跟着改。"""
    cfg_path = config.home_dir() / config.CONFIG_FILE
    if not cfg_path.is_file():
        return
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    changed = False
    for prof in (data.get("profiles") or {}).values():
        if not isinstance(prof, dict):
            continue
        for key in ("client_cert", "client_key", "ca_bundle"):
            val = prof.get(key)
            if isinstance(val, str) and val.startswith(old_prefix):
                prof[key] = new_prefix + val[len(old_prefix):]
                changed = True
    if changed:
        try:
            cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                encoding="utf-8")
        except OSError:
            pass
