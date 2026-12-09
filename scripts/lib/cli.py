#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rmx lib/cli.py — 共享层：客户端构造、确认门禁、审计、名称归一、输出。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import ssl
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import audit, config as cfglib, errors as errmod, jq as jqlib, num, output
from lib import resolve as resolvelib
from lib import workflow as wflib
from lib.client import RedmineClient
from lib.errors import EXIT_CONFIRM, RedmineError
from lib.secrets import backend_name

EXIT_USAGE = errmod.EXIT_USAGE
EXIT_AUTH = errmod.EXIT_AUTH
EXIT_NET = errmod.EXIT_NET
EXIT_OK = errmod.EXIT_OK
def sanitize_api_key(raw: str) -> tuple[str, dict]:
    """清洗从 stdin/getpass 读入的 API Key，返回 (清洗结果, 诊断信息)。

    只处理「输入渠道混入控制字符」这一类坏法：Windows/Git Bash 下用
    `read -s` 输入时按 Ctrl+V 会混入 0x16(SYN)，nginx 会直接返回 400
    且响应体为空，错误信息里完全看不出是 Key 的问题。控制字符不可能属于
    合法 API Key，可安全剔除；但剔除结果必须回显，绝不静默改写。
    """
    stripped = (raw or "").strip()
    cleaned = "".join(ch for ch in stripped if ord(ch) >= 32 and ord(ch) != 127)
    info = {
        "removed_control_chars": len(stripped) - len(cleaned),
        "length_before": len(stripped),
        "length_after": len(cleaned),
        "is_40hex": (len(cleaned) == 40 and
                     all(c in "0123456789abcdefABCDEF" for c in cleaned)),
    }
    return cleaned, info
def make_client(args) -> tuple[RedmineClient, dict]:
    """从 args 取 profile，构造客户端。配置缺失抛 RedmineError。"""
    loaded = cfglib.load_profile(getattr(args, "profile", None))
    cfg = loaded["config"]
    problems = cfglib.validate_profile(cfg, need_key=True)
    if problems:
        hint = "首次使用运行: rmx setup（交互式引导）；或 rmx config init / 设置 REDMINE_URL / REDMINE_API_KEY"
        if cfg.get("unconfigured"):
            known = list(cfglib._load_config_file().get("profiles", {}).keys())
            hint = (f"身份 [{cfg.get('profile')}] 未配置；现有身份：" + "、".join(known)
                    + "。显式带 --profile <身份> 再跑，或 config init 新建")
        raise RedmineError("CONFIG_INCOMPLETE", "；".join(problems),
                           hint=hint, exit_code=EXIT_AUTH)
    client = RedmineClient(cfg)
    wflib.set_profile(cfg.get("profile"))   # 工作流观测按身份分文件
    timeout = getattr(args, "timeout", None)
    if timeout:
        client.timeout = timeout
    switch = getattr(args, "as_user", None)
    if switch:
        client.set_switch_user(switch)
        try:
            warn_switch_user(client, args)
        except RedmineError:
            pass        # 探测失败不该挡住主命令，服务端仍会按普通账号处理
    return client, cfg
def warn_switch_user(client: RedmineClient, args) -> None:
    """--as 只对管理员生效（普通账号被静默忽略），必须明确告知，不能假装成功。"""
    if not getattr(args, "as_user", None):
        return
    me = client.whoami()
    if not me.get("admin"):
        output.warn("--as 代查仅管理员账号生效；当前账号非管理员，"
                    f"X-Redmine-Switch-User 将被服务端忽略，返回的仍是自己的数据（as={args.as_user}）")
def confirm_or_exit(args, summary: str) -> None:
    """写操作三态门禁：dry-run / TTY 确认 / 非 TTY 无 --yes 退 10。"""
    if getattr(args, "dry_run", False):
        return  # 调用方已打印 payload
    if getattr(args, "yes", False):
        return
    if sys.stdin.isatty():
        try:
            ans = input(f"确认执行? [{summary}] 输入 yes 继续: ")
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if ans.strip().lower() == "yes":
            return
        print("已取消。", file=sys.stderr)
        sys.exit(EXIT_OK)
    raise RedmineError(
        "CONFIRM_REQUIRED",
        f"非交互环境执行写操作需要 --yes。将执行: {summary}",
        hint="确认无误后加 --yes 重跑；先加 --dry-run 预览 payload。",
        exit_code=EXIT_CONFIRM)
def audit_call(args, client: RedmineClient | None, method, path, params=None,
               ok=True, t0=None, dry_run=False, status=None):
    dt = int((time.time() - t0) * 1000) if t0 else 0
    key = getattr(client, "api_key", None) if client else os.environ.get("REDMINE_API_KEY")
    profile = (getattr(client, "profile", None) if client else None) \
        or getattr(args, "profile", None) or cfglib.resolve_profile()
    audit.log(cmd=args.__dict__.get("rmx_cmd", "unknown"), method=method, path=path,
              params=params, ok=ok, duration_ms=dt, dry_run=dry_run,
              api_key=key, status=status, profile=profile)
def normalize_args(args, client, project_id=None) -> None:
    """把名称类参数就地换成 id：--tracker 任务 / --status 已解决 / --priority 高 /
    --activity 开发 / --assignee 张三 / --version v1.0.0。数字原样通过。

    解析失败会抛 RedmineError（带可选值清单），不会静默传个错 id 给服务端。
    """
    for attr, kind in (("tracker", "tracker"), ("priority", "priority"),
                       ("status", "status"), ("activity", "activity")):
        val = getattr(args, attr, None)
        if val is None or val == "":
            continue
        if attr == "status" and str(val) in ("open", "closed", "*"):
            continue  # 过滤器语义，交给 API
        setattr(args, attr, resolvelib.resolve_enum(client, kind, val))
    if getattr(args, "assignee", None) not in (None, ""):
        args.assignee = resolvelib.resolve_user(client, args.assignee, project_id)
    if getattr(args, "user", None) not in (None, ""):
        args.user = resolvelib.resolve_user(client, args.user, project_id)
    if getattr(args, "version", None) not in (None, ""):
        args.version = resolvelib.resolve_version(client, project_id, args.version)
def default_project_of(cfg) -> str | None:
    val = (cfg or {}).get("default_project")
    return str(val) if val not in (None, "") else None
def meta_with_warnings(meta: dict | None, warnings: list[str]) -> dict:
    m = dict(meta or {})
    if warnings:
        m["warnings"] = warnings
    return m
def emit(args, data, meta=None, md=None):
    """统一输出：按全局开关做字段投影/紧凑 JSON（md 模式原样输出）。

    描述截断只由 cmd_issue_show 负责，不在这里做：dry-run 预览与非 issue 命令
    的 description 必须原样输出，否则预览与实际写入的内容不一致。
    """
    expr = getattr(args, "jq", None)
    if expr:
        # --jq 先脱敏再过滤：过滤结果里也不会带出凭据
        results = jqlib.run(expr, output.redact(data))
        print(jqlib.render(results))
        return
    if md is None:
        fields = getattr(args, "fields", None)
        if fields:
            data = output.restrict_fields(
                data, [f.strip() for f in fields.split(",") if f.strip()])
    output.emit_ok(data, meta, md=md,
                   compact=getattr(args, "compact", False),
                   quiet=getattr(args, "quiet", False))
