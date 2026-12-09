# -*- coding: utf-8 -*-
"""rmx cmd/time.py — 耗时：list（含按群组）/log（含批量）/update。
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
from lib import resolve as resolvelib, rules as ruleslib, tz as tzlib
from lib.client import RedmineClient
from lib.errors import EXIT_CONFIRM, RedmineError
from lib.secrets import backend_name, remove_credential, save_credential
from lib.cli import (
    EXIT_OK,
    EXIT_USAGE,
    audit_call,
    confirm_or_exit,
    default_project_of,
    emit,
    make_client,
    meta_with_warnings,
    normalize_args,
)

def _time_params(args) -> dict:
    params: dict = {}
    if args.project:
        params["project_id"] = args.project
    if getattr(args, "issue", None):
        params["issue_id"] = args.issue
    if args.user:
        params["user_id"] = args.user
    if args.from_date:
        params["from"] = args.from_date
    if args.to_date:
        params["to"] = args.to_date
    if args.spent_on:
        params["spent_on"] = args.spent_on
    return params
def cmd_time_list(args) -> int:
    client, cfg = make_client(args)
    if not args.project:
        args.project = default_project_of(cfg)
    if args.project:
        args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    params = _time_params(args)
    if getattr(args, "group", None):
        return _time_list_by_group(client, args, params)
    t0 = time.time()
    if getattr(args, "all", False):
        entries, meta = client.get_all("/time_entries.json", params)
    else:
        # 默认一页：不带时间范围的 time list 会命中全库，全量曾实测 2.6MB
        if not (args.from_date or args.to_date or args.spent_on):
            warnings_list = ["未指定时间范围（--from/--to/--spent-on），只返回最新 "
                             f"{args.limit or 25} 条；要全量加 --all，按范围查更省"]
        else:
            warnings_list = []
        params["limit"] = args.limit or 25
        data = client.get("/time_entries.json", params) or {}
        entries = data.get("time_entries", [])
        meta = {"total": data.get("total_count"), "returned": len(entries)}
        params["_warnings"] = warnings_list
    audit_call(args, client, "GET", "/time_entries.json", params, t0=t0)
    for e in entries:
        e["hours_value"] = num.parse_hours(e.get("hours"))
    emit(args, entries, meta_with_warnings(meta, params.pop("_warnings", [])),
         md=output.md_table(["#", "日期", "项目", "问题", "人", "活动", "工时", "备注"],
                            [[e.get("id"), e.get("spent_on"),
                              output.pick(e, "project", "name"),
                              output.pick(e, "issue", "id", default="-"),
                              output.pick(e, "user", "name"),
                              output.pick(e, "activity", "name"),
                              num.fmt_hours(e.get("hours_value")),
                              e.get("comments") or "-"] for e in entries],
                            "耗时记录") if args.md else None)
    return EXIT_OK
def _time_list_by_group(client, args, params) -> int:
    """按群组汇总：逐成员查同一时间窗后合并（Redmine 没有按群组过滤工时的端点）。"""
    if not (args.from_date or args.to_date or args.spent_on):
        raise RedmineError(
            "RANGE_REQUIRED",
            "按部门/群组查耗时必须给时间范围，否则等于全库扫描",
            hint="加 --from 2026-12-01 --to 2026-12-07，或 --spent-on 2026-12-08",
            exit_code=EXIT_USAGE)
    gid = resolvelib.resolve_group(client, args.group)
    members = resolvelib.group_members(client, gid)
    if not members:
        raise RedmineError("EMPTY_GROUP", f"群组 {args.group} 没有成员", exit_code=EXIT_USAGE)
    base = {k: v for k, v in params.items() if k != "user_id"}
    entries, seen, warnings_list = [], set(), []
    t0 = time.time()
    for m in members:
        p = dict(base, user_id=m["id"])
        rows, _meta = client.get_all("/time_entries.json", p)
        for e in rows:
            if e.get("id") in seen:
                continue
            seen.add(e.get("id"))
            entries.append(e)
    audit_call(args, client, "GET", "/time_entries.json", dict(base, group_id=gid), t0=t0)
    entries.sort(key=lambda e: (e.get("spent_on") or "", e.get("id") or 0), reverse=True)
    total_hours = 0.0
    for e in entries:
        e["hours_value"] = num.parse_hours(e.get("hours"))
        total_hours += e["hours_value"] or 0
        e["user_name"] = next((m["name"] for m in members
                               if m["id"] == output.pick(e, "user", "id")), None)
    if args.user:
        warnings_list.append("--user 已忽略：按群组查询会覆盖全部成员")
    meta = {"total": len(entries), "returned": len(entries), "group_id": gid,
            "group": args.group, "members": len(members),
            "hours_total": round(total_hours, 2),
            "range": {"from": args.from_date, "to": args.to_date,
                      "spent_on": args.spent_on}}
    emit(args, entries, meta_with_warnings(meta, warnings_list),
         md=output.md_table(["#", "日期", "人", "项目", "问题", "活动", "工时", "备注"],
                            [[e.get("id"), e.get("spent_on"), e.get("user_name"),
                              output.pick(e, "project", "name"),
                              output.pick(e, "issue", "id", default="-"),
                              output.pick(e, "activity", "name"),
                              num.fmt_hours(e.get("hours_value")),
                              e.get("comments") or "-"] for e in entries],
                            f"{args.group} 耗时（{args.from_date or ''}~{args.to_date or ''}，"
                            f"{len(entries)} 条 / {total_hours:g}h）") if args.md else None)
    return EXIT_OK
def cmd_time_log(args) -> int:
    if getattr(args, "batch", None):
        return _time_log_batch(args)
    if not args.hours:
        raise RedmineError("MISSING_HOURS", "time log 需要 --hours", exit_code=EXIT_USAGE)
    if bool(args.issue) == bool(args.project):
        raise RedmineError("TARGET_REQUIRED", "--issue 与 --project 必须二选一",
                           exit_code=EXIT_USAGE)
    te: dict = {"hours": float(args.hours)}
    if args.issue:
        te["issue_id"] = args.issue
    else:
        te["project_id"] = args.project
    client, cfg = make_client(args)
    if args.project:
        args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    if args.issue is None and args.project:
        te["project_id"] = args.project
    if args.spent_on:
        te["spent_on"] = args.spent_on
    if args.activity:
        te["activity_id"] = args.activity
    if args.comment:
        if len(args.comment) > 255:
            raise RedmineError("COMMENT_TOO_LONG", "comments 上限 255 字符",
                               exit_code=EXIT_USAGE)
        te["comments"] = args.comment
    if args.user:
        te["user_id"] = args.user

    # 个人层缺省值：只在用户没写 --activity 时补，来源写进 warnings 便于追责
    default_warn: list[str] = []
    try:
        _pd = ruleslib.defaults(ruleslib.load())
    except ValueError:
        _pd = {}
    if not te.get("activity_id") and _pd.get("activity"):
        te["activity_id"] = resolvelib.resolve_enum(client, "activity", str(_pd["activity"]))
        default_warn.append(f"未给 --activity，按个人默认补为「{_pd['activity']}」"
                            f"（rules.personal.json defaults.activity）")

    path = "/time_entries.json"
    payload = {"time_entry": te}
    _check_time_rules(te)
    if getattr(args, "dedupe", False):
        dup = _find_duplicate_time_entry(client, te, cfg)
        if dup:
            emit(args, {"skipped": True, "reason": "ALREADY_LOGGED",
                        "existing": {"id": dup.get("id"), "hours": dup.get("hours"),
                                     "spent_on": dup.get("spent_on"),
                                     "comments": dup.get("comments")},
                        "url": f"{client.base_url}/time_entries/{dup.get('id')}"},
                 {"warnings": ["已存在同人同日同工时的记录，本次未写入；"
                               "确实要记两条请去掉 --dedupe"]})
            audit_call(args, client, "POST", path, ok=True, status="skipped")
            return EXIT_OK
    day = te.get("spent_on") or tzlib.server_today(cfg or {})[0]
    day = day.isoformat() if hasattr(day, "isoformat") else str(day)
    try:
        _rules = ruleslib.load()
    except ValueError:
        _rules = None
    day_warnings = _warn_daily_limit(_rules, day, _daily_hours(client, cfg, day), te["hours"])
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "POST", "path": path, "payload": payload},
             {"warnings": (default_warn + day_warnings) or None})
        audit_call(args, client, "POST", path, ok=True, dry_run=True)
        return EXIT_OK
    summary = f"报工 {te['hours']}h → {'issue ' + str(te['issue_id']) if args.issue else 'project ' + str(te['project_id'])}"
    confirm_or_exit(args, summary)
    t0 = time.time()
    data = client.request("POST", path, body=payload)
    audit_call(args, client, "POST", path, t0=t0)
    created = (data or {}).get("time_entry", {})
    # 未显式指定日期时，服务端回填的 spent_on 就是「服务器今天」，记下来供查重与体检使用
    if not te.get("spent_on") and created.get("spent_on"):
        tzlib.record_observed(created["spent_on"], source="time-log",
                              profile=getattr(args, "profile", None))
    emit(args, {"id": created.get("id"), "hours": created.get("hours"),
                "spent_on": created.get("spent_on")},
         {"warnings": (default_warn + day_warnings) or None})
    return EXIT_OK
def _time_log_batch(args) -> int:
    """一次写多条工时（日报通常十几条，逐条跑命令既慢又容易漏）。"""
    src = args.batch
    try:
        raw = sys.stdin.read() if src == "-" else Path(os.path.expanduser(src)).read_text(encoding="utf-8")
        items = json.loads(raw)
    except (OSError, json.JSONDecodeError) as e:
        raise RedmineError("BAD_BATCH", f"批量文件读取/解析失败: {e}",
                           hint='格式: [{"issue":123,"hours":2,"activity":"开发","comment":"开发"}]',
                           exit_code=EXIT_USAGE) from None
    if isinstance(items, dict) and "items" in items:
        items = items["items"]
    if not isinstance(items, list) or not items:
        raise RedmineError("BAD_BATCH", "批量内容必须是非空数组", exit_code=EXIT_USAGE)
    client, cfg = make_client(args)
    try:
        _rules = ruleslib.load()
    except ValueError as e:
        raise RedmineError("RULES_INVALID", str(e), exit_code=EXIT_USAGE) from None
    plan = []
    for idx, it in enumerate(items):
        if not isinstance(it, dict) or not it.get("issue") or it.get("hours") in (None, ""):
            raise RedmineError("BAD_BATCH", f"第 {idx + 1} 条缺少 issue 或 hours",
                               exit_code=EXIT_USAGE)
        te = {"issue_id": int(it["issue"]), "hours": float(it["hours"])}
        if it.get("spent_on"):
            te["spent_on"] = it["spent_on"]
        if it.get("activity") not in (None, ""):
            te["activity_id"] = resolvelib.resolve_enum(client, "activity", it["activity"])
        if it.get("comment"):
            if len(str(it["comment"])) > 255:
                raise RedmineError("COMMENT_TOO_LONG", f"第 {idx + 1} 条 comments 超 255 字符",
                                   exit_code=EXIT_USAGE)
            te["comments"] = str(it["comment"])
        missing = ruleslib.check_time_log(te, _rules)
        if missing:
            raise RedmineError(
                "RULE_VIOLATION",
                f"第 {idx + 1} 条缺少必填：{'、'.join(missing)}",
                hint=f"规则来自 {ruleslib.path()}；批量每条都要满足",
                exit_code=errmod.EXIT_INVALID)
        plan.append(te)
    if args.dry_run:
        emit(args, {"dry_run": True, "count": len(plan),
                    "payloads": [{"time_entry": p} for p in plan]})
        return EXIT_OK
    confirm_or_exit(args, f"批量报工 {len(plan)} 条")
    dedupe = args.dedupe if args.dedupe is not None else True   # 批量默认查重
    results, t0 = [], time.time()
    try:
        _rules = ruleslib.load()
    except ValueError:
        _rules = None
    _day_totals: dict = {}
    for i, te in enumerate(plan):
        _d = te.get("spent_on") or str(tzlib.server_today(cfg or {})[0])
        _d = _d.isoformat() if hasattr(_d, "isoformat") else str(_d)
        if _d not in _day_totals:
            _day_totals[_d] = _daily_hours(client, cfg, _d)
        if dedupe:
            dup = _find_duplicate_time_entry(client, te, cfg)
            if dup:
                results.append({"index": i, "skipped": True, "existing_id": dup.get("id")})
                continue
        try:
            data = client.request("POST", "/time_entries.json", body={"time_entry": te})
            _day_totals[_d] = _day_totals.get(_d, 0.0) + (num.parse_hours(te.get("hours")) or 0.0)
            created = (data or {}).get("time_entry", {})
            results.append({"index": i, "id": created.get("id"),
                            "hours": created.get("hours"),
                            "spent_on": created.get("spent_on")})
        except RedmineError as e:
            results.append({"index": i, "ok": False, "code": e.code, "message": e.message})
    audit_call(args, client, "POST", "/time_entries.json", t0=t0)
    failed = [r for r in results if r.get("ok") is False]
    skipped = [r for r in results if r.get("skipped")]
    _warns = []
    for _d, _tot in _day_totals.items():
        _warns += _warn_daily_limit(_rules, _d, _tot, 0.0)
    emit(args, results, {"total": len(plan), "written": len(plan) - len(failed) - len(skipped),
                         "skipped": len(skipped), "failed": len(failed),
                         **({"warnings": _warns} if _warns else {})})
    if failed:
        raise RedmineError("BATCH_PARTIAL", f"{len(failed)} 条写入失败",
                           hint="看 data 里的 code/message；失败的可以修正后单独重试",
                           exit_code=errmod.EXIT_INVALID)
    return EXIT_OK
def _daily_hours(client, cfg, day, include_id=None) -> float:
    """当天已记工时合计（含代报时指定的人），用于超限提醒。"""
    params = {"spent_on": day, "limit": 100, "user_id": "me"}
    try:
        data = client.get("/time_entries.json", params) or {}
    except RedmineError:
        return 0.0
    total = 0.0
    for e in data.get("time_entries", []):
        if include_id is not None and e.get("id") == include_id:
            continue
        total += num.parse_hours(e.get("hours")) or 0.0
    return total

def _warn_daily_limit(rules, day: str, existing: float, adding: float) -> list[str]:
    """超过企业单日上限只提醒，不阻断（真实存在的加班要能记）。"""
    limit = ruleslib.daily_limit(rules)
    if limit is None:
        return []
    if existing + adding > limit:
        return [f"当天已记 {existing:g}h，再加 {adding:g}h 共 {existing + adding:g}h，"
                f"超过企业单日上限 {limit:g}h；确认无误可继续提交"]
    return []

def _check_time_rules(te: dict) -> None:
    """按 rules.json 做本地必填预校验，避免发出注定 422 的请求。"""
    try:
        rules = ruleslib.load()
    except ValueError as e:
        raise RedmineError("RULES_INVALID", str(e),
                           hint=f"修好 {ruleslib.path()} 或删除该文件关闭校验",
                           exit_code=EXIT_USAGE) from None
    missing = ruleslib.check_time_log(te, rules)
    if missing:
        raise RedmineError(
            "RULE_VIOLATION",
            f"本实例要求工时必填：{'、'.join(missing)}（当前缺失）",
            hint=f"补齐后重试；规则来自 {ruleslib.path()}，可由管理员修改",
            exit_code=errmod.EXIT_INVALID)

def _find_duplicate_time_entry(client, te, cfg):
    """同人 + 同日 + 同工时 +（同活动或同备注）视为重复，用于重试幂等。"""
    if te.get("spent_on"):
        day = te["spent_on"]
    else:
        # 用服务器「今天」而不是客户端本地日期：跨时区时两者可能差一天，
        # 差一天会让查重窗口错位，进而重复写入。
        day, _src = tzlib.server_today(cfg or {})
        day = day.isoformat() if hasattr(day, "isoformat") else str(day)
    params = {"spent_on": day, "limit": 100}
    if te.get("issue_id"):
        params["issue_id"] = te["issue_id"]
    elif te.get("project_id"):
        params["project_id"] = te["project_id"]
    params["user_id"] = te.get("user_id") or "me"
    data = client.get("/time_entries.json", params) or {}
    for e in data.get("time_entries", []):
        if num.parse_hours(e.get("hours")) != te["hours"]:
            continue
        # 活动与备注都要对上才算同一条：同活动不同备注 = 两件不同的事，应当都能记
        if te.get("activity_id") is not None:
            if (e.get("activity") or {}).get("id") != te["activity_id"]:
                continue
        if (e.get("comments") or "") != (te.get("comments") or ""):
            continue
        return e
    return None
def cmd_time_update(args) -> int:
    """修改单条耗时（PUT /time_entries/:id.json）。只改传入的字段，先 GET 原值做对比预览。"""
    client, cfg = make_client(args)
    # 先取原值（无权限/不存在会在这里报错）
    t0 = time.time()
    cur = client.get(f"/time_entries/{args.id}.json")
    audit_call(args, client, "GET", f"/time_entries/{args.id}.json", t0=t0)
    cur_te = (cur or {}).get("time_entry", {})

    te: dict = {}
    if args.hours is not None:
        te["hours"] = float(args.hours)
    if args.spent_on:
        te["spent_on"] = args.spent_on
    if args.activity:
        te["activity_id"] = args.activity
    if args.issue:
        te["issue_id"] = args.issue
    if args.comment is not None:
        if len(args.comment) > 255:
            raise RedmineError("COMMENT_TOO_LONG", "comments 上限 255 字符",
                               exit_code=EXIT_USAGE)
        te["comments"] = args.comment
    if args.user:
        te["user_id"] = args.user
    if not te:
        raise RedmineError("NOTHING_TO_UPDATE",
                           "未指定任何要修改的字段（--hours/--spent-on/--activity/--issue/--comment/--user）",
                           exit_code=EXIT_USAGE)

    path = f"/time_entries/{args.id}.json"
    payload = {"time_entry": te}
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path,
                   "current": {"hours": cur_te.get("hours"), "spent_on": cur_te.get("spent_on"),
                               "comments": cur_te.get("comments")},
                   "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    changes = "; ".join(f"{k}: {cur_te.get(k)} → {v}" for k, v in te.items())
    confirm_or_exit(args, f"修改耗时 #{args.id}（{changes}）")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"id": args.id, "updated": te})
    return EXIT_OK
