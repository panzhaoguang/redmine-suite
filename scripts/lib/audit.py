# -*- coding: utf-8 -*-
"""JSONL 审计日志。0600 权限，header 全不落盘，参数先过脱敏。

每个身份一个文件：`<home>/users/<profile>/audit.log`（多人共用一台机时，
「这条工时是谁提的」必须能从日志直接看出来，不能只记一个 null）。

超过 5MB 自动轮转一份：`audit.log` → `audit.log.1`（覆盖旧的 .1，只留一代）。
写满再切，避免日志无限增长又不需要复杂的归档策略；要保留更久就把 .1 拷走。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import config
from .output import mask

MAX_BYTES = 5 * 1024 * 1024      # 单文件上限 5MB
BACKUP_SUFFIX = ".1"


def log(cmd: str, method: str, path: str, params: dict | None = None,
        status: int | None = None, ok: bool = True, duration_ms: int = 0,
        dry_run: bool = False, api_key: str | None = None,
        profile: str | None = None) -> None:
    try:
        prof = profile or config.resolve_profile()
        root = config.ensure_layout(prof)
        if not root.is_dir():
            return      # 身份未配置（多身份漏了 --profile）：不留空目录、不吵
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "profile": prof,
            "cmd": cmd,
            "method": method,
            "path": path,
            "params": _sanitize(params or {}),
            "status": status,
            "ok": ok,
            "duration_ms": duration_ms,
            "dry_run": dry_run,
        }
        line = json.dumps(entry, ensure_ascii=False)
        line = mask(line, api_key)
        path_file: Path = root / config.AUDIT_FILE
        _rotate_if_needed(path_file, len(line.encode("utf-8")))
        with open(path_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        try:
            os.chmod(path_file, 0o600)
        except OSError:
            pass
    except Exception as e:  # 审计失败不阻塞主流程，但要让人知道
        print(f"警告: 审计日志写入失败: {e}", file=sys.stderr)


def _rotate_if_needed(path_file: Path, incoming: int) -> None:
    """超过上限就把当前文件挪成 .1（同名覆盖），下一次写入从空文件开始。"""
    try:
        size = path_file.stat().st_size
    except OSError:
        return
    if size + incoming <= MAX_BYTES:
        return
    backup = path_file.with_name(path_file.name + BACKUP_SUFFIX)
    try:
        os.replace(path_file, backup)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def _sanitize(params: dict) -> dict:
    """移除敏感参数。header 不记录；万一有人把 key 塞进 params 也清掉。"""
    drop = {"key", "api_key", "password", "token"}
    return {k: ("<removed>" if k.lower() in drop else v) for k, v in params.items()}
