# -*- coding: utf-8 -*-
"""JSONL 审计日志。0600 权限，header 全不落盘，参数先过脱敏。"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import config
from .output import mask


def log(cmd: str, method: str, path: str, params: dict | None = None,
        status: int | None = None, ok: bool = True, duration_ms: int = 0,
        dry_run: bool = False, api_key: str | None = None) -> None:
    try:
        root = config.ensure_dirs()
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "profile": None,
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
        with open(path_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        try:
            os.chmod(path_file, 0o600)
        except OSError:
            pass
    except Exception as e:  # 审计失败不阻塞主流程，但要让人知道
        print(f"警告: 审计日志写入失败: {e}", file=sys.stderr)


def _sanitize(params: dict) -> dict:
    """移除敏感参数。header 不记录；万一有人把 key 塞进 params 也清掉。"""
    drop = {"key", "api_key", "password", "token"}
    return {k: ("<removed>" if k.lower() in drop else v) for k, v in params.items()}
