# -*- coding: utf-8 -*-
"""rmx cmd/issue.py — 问题：list/show/create/update/transition/subtask/close/reopen/assign/comment。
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
from lib import resolve as resolvelib, rules as ruleslib, workflow as workflowlib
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

ISSUE_LIST_FILTERS = ("tracker_id", "priority_id", "status_id", "assigned_to_id",
                       "parent_id", "project_id", "subproject_id", "author_id")
def _issue_summary(issue: dict) -> dict:
    """issue list 的 JSON 默认投影：只回决策需要的字段（--full 取原始对象）。"""
    return {
        "id": issue.get("id"),
        "project": output.pick(issue, "project", "name"),
        "tracker": output.pick(issue, "tracker", "name"),
        "status": output.pick(issue, "status", "name"),
        "priority": output.pick(issue, "priority", "name"),
        "assigned_to": output.pick(issue, "assigned_to", "name"),
        "subject": issue.get("subject"),
        "due_date": issue.get("due_date"),
        "done_ratio": issue.get("done_ratio"),
        "updated_on": issue.get("updated_on"),
    }
def _norm_assignee(client, value, project_id=None):
    """指派人支持姓名/login/id/me：数字与 me 原样，其余按「项目成员 + 见过的人」解析。"""
    if value in (None, ""):
        return value
    text = str(value).strip()
    if text.isdigit() or text.lower() in ("me", "我"):
        return value
    return resolvelib.resolve_user(client, text, project_id)


def cmd_issue_list(args) -> int:
    client, cfg = make_client(args)
    project_explicit = bool(args.project)
    if not args.project:
        args.project = default_project_of(cfg)
    if args.project:
        args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    params: dict = {}
    warnings_list: list = []
    if args.project:
        params["project_id"] = args.project
    query_id = None
    if getattr(args, "query", None) is not None:
        query_id = resolvelib.resolve_query(client, args.query, args.project)
        params["query_id"] = query_id
    else:
        # 任务清单默认只看未关闭：不传 / 传空串都按 open 处理；
        # 要看全部显式 `--status '*'`，只看已关闭用 `--status closed`
        params["status_id"] = (args.status or "").strip() or "open"
    if args.assigned:
        params["assigned_to_id"] = args.assigned
    if args.tracker:
        params["tracker_id"] = args.tracker
    if args.priority:
        params["priority_id"] = args.priority
    if args.parent:
        params["parent_id"] = args.parent
    if args.no_subproject:
        params["subproject_id"] = "!*"
    if args.updated_since:
        params["updated_on"] = f">={args.updated_since}"  # urlencode 处理特殊字符
    if args.due_before:
        params["due_date"] = f"<={args.due_before}"
    if getattr(args, "fixed_version", None):
        params["fixed_version_id"] = args.fixed_version
    for cf in args.cf or []:
        k, _, v = cf.partition("=")
        params[f"cf_{k}"] = v
    if query_id is not None:
        if not project_explicit:
            # 默认项目只对「自己拼条件」生效，不能偷偷缩小已存查询的范围
            params.pop("project_id", None)
        ignored = [k for k in ("status_id", "assigned_to_id", "tracker_id", "priority_id",
                               "parent_id", "updated_on", "due_date", "fixed_version_id")
                   if k in params]
        ignored += [k for k in params if str(k).startswith("cf_")]
        for k in ignored:
            params.pop(k, None)
        flags = {"--status": args.status, "--assigned": args.assigned,
                 "--tracker": args.tracker, "--priority": args.priority,
                 "--parent": args.parent, "--updated-since": args.updated_since,
                 "--due-before": args.due_before, "--cf": args.cf,
                 "--fixed-version": getattr(args, "fixed_version", None)}
        passed = [k for k, v in flags.items() if v]
        if ignored or passed:
            warnings_list.append(
                f"已存查询 #{query_id} 自带筛选条件，以下参数被忽略: "
                f"{', '.join(passed or ignored)}")
    if args.sort:
        params["sort"] = args.sort
    if args.include:
        params["include"] = args.include  # 列表仅支持 attachments/relations
    if not args.all:
        params["limit"] = args.limit or 25

    t0 = time.time()
    if args.all:
        issues, meta = client.get_all("/issues.json", params)
    else:
        data = client.get("/issues.json", params)
        issues = (data or {}).get("issues", [])
        meta = {"total": (data or {}).get("total_count"), "returned": len(issues),
                "endpoint": "/issues.json"}
    audit_call(args, client, "GET", "/issues.json", params, t0=t0)
    try:
        resolvelib.remember_people(client, issues, args.project)
    except Exception:
        pass
    if not args.md and not getattr(args, "full", False):
        issues = [_issue_summary(i) for i in issues]   # 列表默认只回摘要字段，省 token
    if query_id is not None:
        meta = dict(meta, query_id=query_id, status_filter=f"query:{query_id}")
    else:
        status_filter = params.get("status_id", "open")
        meta = dict(meta, status_filter=status_filter)
        if status_filter == "*":
            warnings_list.append("本次包含已关闭问题（--status '*'）；默认口径是只看未关闭")
    emit(args, issues, meta_with_warnings(meta, warnings_list),
         md=output.md_table(
             ["#", "状态", "跟踪", "进度", "指派", "主题", "到期"],
             [output.fmt_issue_row(i) for i in issues],
             "问题列表（未关闭）" if params.get("status_id") == "open"
             else "问题列表（含已关闭）" if params.get("status_id") == "*"
             else "问题列表") if args.md else None)
    return EXIT_OK
def _md_issue(issue: dict, max_desc: int | None) -> str:
    """issue show --md：人读摘要（标题行 + 关键字段 + 描述 + 最近 3 条评论）。"""
    desc = issue.get("description") or ""
    if max_desc and len(desc) > max_desc:
        desc = desc[:max_desc] + f"…(已截断，原文 {len(desc)} 字，--full 查看完整)"
    p = output.pick
    facts = [f"状态：{p(issue, 'status', 'name', default='?')}",
             f"跟踪：{p(issue, 'tracker', 'name', default='?')}",
             f"优先级：{p(issue, 'priority', 'name', default='?')}",
             f"指派：{p(issue, 'assigned_to', 'name', default='未指派')}",
             f"进度：{issue.get('done_ratio', 0)}%",
             f"到期：{issue.get('due_date') or '-'}",
             f"更新：{issue.get('updated_on') or '-'}"]
    parent = p(issue, "parent", "id")
    if parent:
        facts.append(f"父任务：#{parent}")
    lines = [f"## #{issue.get('id')} {issue.get('subject')}", "", "- " + " | ".join(facts)]
    if desc:
        lines += ["", "### 描述", desc]
    all_j = issue.get("journals") or []
    noted = [j for j in all_j if (j.get("notes") or "").strip()]
    if noted:
        lines += ["", f"### 最近评论（共 {len(all_j)} 条，显示最近 {min(3, len(noted))} 条）"]
        for j in noted[-3:]:
            who = p(j, "user", "name", default=str(p(j, "user", "id", default="?")))
            lines.append(f"- {j.get('created_on')} {who}：{(j.get('notes') or '').strip()}")
    return "\n".join(lines)
def cmd_issue_show(args) -> int:
    client, cfg = make_client(args)
    include = args.include
    brief = bool(getattr(args, "brief", False))
    if (brief or args.md) and not include:
        include = "journals"      # 摘要/markdown 需要评论
    params = {"include": include} if include else None
    t0 = time.time()
    data = client.get(f"/issues/{args.id}.json", params)
    audit_call(args, client, "GET", f"/issues/{args.id}.json", params, t0=t0)
    issue = (data or {}).get("issue", data)
    try:
        resolvelib.remember_people(client, [issue])
    except Exception:
        pass
    full = bool(getattr(args, "full", False))
    max_desc = None if full else getattr(args, "max_desc", 500)
    if args.md:
        emit(args, None, md=_md_issue(issue, max_desc))
        return EXIT_OK
    if brief:
        payload = output.brief_issue(issue)
    else:
        payload = output.truncate_descriptions(issue, max_desc)
    if isinstance(payload, dict):
        payload = dict(payload, url=f"{client.base_url}/issues/{args.id}")
    emit(args, payload)
    return EXIT_OK
def _issue_payload_from_args(args) -> dict:
    issue: dict = {}
    if getattr(args, "project", None):
        issue["project_id"] = args.project
    if getattr(args, "tracker", None):
        issue["tracker_id"] = args.tracker
    if getattr(args, "subject", None):
        issue["subject"] = args.subject
    if getattr(args, "desc_file", None):
        issue["description"] = open(os.path.expanduser(args.desc_file), encoding="utf-8").read()
    elif getattr(args, "desc", None):
        issue["description"] = args.desc
    if getattr(args, "assignee", None):
        issue["assigned_to_id"] = args.assignee
    if getattr(args, "priority", None):
        issue["priority_id"] = args.priority
    if getattr(args, "category", None):
        issue["category_id"] = args.category
    if getattr(args, "version", None):
        issue["fixed_version_id"] = args.version
    if getattr(args, "parent", None):
        issue["parent_issue_id"] = args.parent
    if getattr(args, "estimate", None):
        issue["estimated_hours"] = args.estimate
    if getattr(args, "due", None):
        issue["due_date"] = args.due
    if getattr(args, "status", None):
        issue["status_id"] = args.status
    if getattr(args, "progress", None) is not None:
        issue["done_ratio"] = args.progress
    if getattr(args, "is_private", False):
        issue["is_private"] = True
    if getattr(args, "watcher_ids", None):
        issue["watcher_user_ids"] = args.watcher_ids
    for cf in args.cf or []:
        k, _, v = cf.partition("=")
        issue.setdefault("custom_fields", []).append({"id": int(k), "value": v})
    if args.note:
        issue["notes"] = args.note
    if args.private_note:
        issue["notes"] = args.private_note
        issue["private_notes"] = True
    return issue
def cmd_issue_create(args) -> int:
    if not args.subject:
        raise RedmineError("MISSING_SUBJECT", "issue create 需要 --subject", exit_code=EXIT_USAGE)
    if args.desc_stdin:
        if args.desc or args.desc_file:
            raise RedmineError("CONFLICT_DESC", "--desc-stdin 不能与 --desc/--desc-file 同时使用",
                               exit_code=EXIT_USAGE)
        args.desc = sys.stdin.read()
    client, cfg = make_client(args)
    if not args.project:
        args.project = default_project_of(cfg)
    if not args.project:
        raise RedmineError(
            "MISSING_PROJECT", "issue create 需要 --project",
            hint="或用 rmx config update --default-project <id|identifier> 设默认项目",
            exit_code=EXIT_USAGE)
    args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    issue = _issue_payload_from_args(args)
    path = "/issues.json"
    payload = {"issue": issue}
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "POST", "path": path, "payload": payload})
        audit_call(args, client, "POST", path, ok=True, dry_run=True)
        return EXIT_OK
    summary = f"在项目 {issue['project_id']} 创建「{issue['subject']}」"
    confirm_or_exit(args, summary)
    t0 = time.time()
    data = client.request("POST", path, body=payload)
    audit_call(args, client, "POST", path, t0=t0)
    created = (data or {}).get("issue", {})
    emit(args, {"id": created.get("id"), "subject": created.get("subject"),
                "url": f"{client.base_url}/issues/{created.get('id')}"})
    return EXIT_OK
def _status_name(client, status_id) -> str:
    """状态 id → 名称（走枚举缓存，不额外发请求）。"""
    try:
        for it in resolvelib.enum_items(client, "status"):
            if it.get("id") == status_id:
                return it.get("name") or str(status_id)
    except RedmineError:
        pass
    return str(status_id)

def cmd_issue_update(args) -> int:
    client, cfg = make_client(args)
    if args.project:
        args.project = resolvelib.resolve_project(client, args.project)
    if getattr(args, "assignee", None) and not args.project:
        # 指派按项目成员解析：先拿到这条 issue 的项目，再让 normalize_args 解析
        brief = _issue_brief(client, args, args.id, include="")
        args.project = (brief.get("project") or {}).get("id")
    normalize_args(args, client, args.project)
    issue = _issue_payload_from_args(args)
    if args.clear_assignee:
        issue["assigned_to_id"] = None
    if not issue:
        raise RedmineError("NOTHING_TO_UPDATE", "未提供任何要更新的字段", exit_code=EXIT_USAGE)
    path = f"/issues/{args.id}.json"
    payload = {"issue": issue}
    if "status_id" in issue:
        # 状态变更同样受企业规则约束（如改为已解决要有评分与审核人）
        cur = {}
        try:
            cur = (client.get(f"/issues/{args.id}.json") or {}).get("issue", {}) or {}
        except RedmineError:
            pass
        _check_transition_rules(_status_name(client, issue["status_id"]), cur, issue)
    if args.dry_run:
        # update 的 dry-run 附带当前值对比
        current = {}
        try:
            cur = client.get(f"/issues/{args.id}.json")
            current = (cur or {}).get("issue", {})
        except RedmineError:
            pass
        emit(args, {"dry_run": True, "method": "PUT", "path": path,
                    "payload": payload, "current": {k: current.get(k) for k in issue}})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    summary = f"更新 #{args.id}: {', '.join(issue.keys())}"
    confirm_or_exit(args, summary)
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"updated": args.id, "fields": list(issue.keys())})
    return EXIT_OK
def _transition_extras(args, client) -> dict:
    """流转时可一并提交的必填字段（企业规则要求，如指派人/日期/评分）。"""
    extra: dict = {}
    if getattr(args, "assignee", None):
        extra["assigned_to_id"] = resolvelib.resolve_user(client, args.assignee)
    if getattr(args, "start_date", None):
        extra["start_date"] = args.start_date
    if getattr(args, "due_date", None):
        extra["due_date"] = args.due_date
    for cf in getattr(args, "cf", None) or []:
        k, _, v = cf.partition("=")
        if not k.strip().isdigit():
            raise RedmineError("BAD_ARGUMENTS", f"--cf 需要 <字段id>=<值>，收到: {cf}",
                               hint="例：--cf 30=5（评分）--cf 25=77（审核人）",
                               exit_code=EXIT_USAGE)
        extra.setdefault("custom_fields", []).append({"id": int(k), "value": v})
    return extra

def _check_transition_rules(target_name: str, issue: dict, payload_issue: dict,
                            tracker: str | None = None) -> None:
    """按 rules.json 校验目标状态的必填项：本次 payload 或当前对象有值即可。

    tracker 用于「同一个状态在不同跟踪器下要求不同」的细分规则。
    """
    try:
        rules = ruleslib.load()
    except ValueError as e:
        raise RedmineError("RULES_INVALID", str(e),
                           hint=f"修好 {ruleslib.path()} 或删除该文件关闭校验",
                           exit_code=EXIT_USAGE) from None
    if tracker is None:
        tracker = output.pick(issue, "tracker", "name")
    missing, hit = ruleslib.check_transition(target_name, issue, payload_issue, rules, tracker)
    if missing:
        raise RedmineError(
            "RULE_VIOLATION",
            f"改为「{hit}」还缺：{'、'.join(missing)}",
            hint=("随流转一起给：--assignee / --start-date / --due-date / --cf <字段id>=<值>；"
                  f"规则来自 {ruleslib.path()}"),
            exit_code=errmod.EXIT_INVALID)

def cmd_issue_transition(args) -> int:
    """语义化状态流转：先校验 allowed_statuses 可达性。支持 --ids 批量。"""
    client, cfg = make_client(args)
    if getattr(args, "ids", None):
        return _transition_batch(client, args, [int(x) for x in str(args.ids).replace(" ", "").split(",") if x])
    t0 = time.time()
    data = client.get(f"/issues/{args.id}.json", {"include": "allowed_statuses"})
    audit_call(args, client, "GET", f"/issues/{args.id}.json", {"include": "allowed_statuses"}, t0=t0)
    issue = (data or {}).get("issue", {})
    allowed = issue.get("allowed_statuses", [])
    if allowed:
        workflowlib.record(client, issue)
    # 解析目标状态：id 或名称
    target_id = None
    if str(args.to).isdigit():
        target_id = int(args.to)
        allowed_names = [s.get("name") for s in allowed]
        if allowed and target_id not in [s.get("id") for s in allowed]:
            raise RedmineError(
                "TRANSITION_NOT_ALLOWED",
                f"状态 {target_id} 不在当前工作流允许的流转目标中（可去: {allowed_names}）",
                hint="查看可用状态: rmx meta statuses；或检查该角色的角色-工作流配置", exit_code=errmod.EXIT_INVALID)
    else:
        match = [s for s in allowed if s.get("name") == args.to]
        if not match:
            allowed_names = [s.get("name") for s in allowed]
            raise RedmineError(
                "TRANSITION_NOT_ALLOWED",
                f"状态「{args.to}」不在允许流转目标中（可去: {allowed_names or '(当前账号无法流转)'}）",
                exit_code=errmod.EXIT_INVALID)
        target_id = match[0]["id"]
    path = f"/issues/{args.id}.json"
    target_name = next((s.get("name") for s in allowed if s.get("id") == target_id),
                       str(args.to))
    payload = {"issue": {"status_id": target_id, **_transition_extras(args, client)}}
    if args.note:
        payload["issue"]["notes"] = args.note
    _check_transition_rules(target_name, issue, payload["issue"])
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path, "payload": payload,
                    "current_status": output.pick(issue, "status", "name")})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"#{args.id} {output.pick(issue, 'status', 'name')} -> {args.to}")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"id": args.id, "from": output.pick(issue, "status", "name"), "to": args.to})
    return EXIT_OK
def _transition_batch(client, args, ids) -> int:
    """批量流转：逐条校验工作流后执行，单条失败不影响其他条目。"""
    if not ids:
        raise RedmineError("MISSING_IDS", "--ids 需要一个或多个 issue id，逗号分隔",
                           exit_code=EXIT_USAGE)
    plan, results = [], []
    for iid in ids:
        try:
            data = client.get(f"/issues/{iid}.json", {"include": "allowed_statuses"}) or {}
        except RedmineError as e:
            results.append({"id": iid, "ok": False, "code": e.code, "message": e.message})
            continue
        issue = data.get("issue", {}) or {}
        allowed = issue.get("allowed_statuses") or []
        if allowed:
            workflowlib.record(client, issue)
        target = None
        if str(args.to).isdigit():
            tid = int(args.to)
            if allowed and tid not in [x.get("id") for x in allowed]:
                results.append({"id": iid, "ok": False, "code": "TRANSITION_NOT_ALLOWED",
                                "message": f"可去: {[x.get('name') for x in allowed]}"})
                continue
            target = tid
        else:
            hit = [x for x in allowed if x.get("name") == args.to]
            if not hit:
                results.append({"id": iid, "ok": False, "code": "TRANSITION_NOT_ALLOWED",
                                "message": f"可去: {[x.get('name') for x in allowed] or '(无权限流转)'}"})
                continue
            target = hit[0]["id"]
        tname = next((x.get("name") for x in allowed if x.get("id") == target), str(args.to))
        extra = _transition_extras(args, client)
        try:
            _check_transition_rules(tname, issue, {"status_id": target, **extra})
        except RedmineError as e:
            results.append({"id": iid, "ok": False, "code": e.code, "message": e.message})
            continue
        plan.append({"id": iid, "status_id": target, "extra": extra,
                     "from": output.pick(issue, "status", "name")})
    if args.dry_run:
        emit(args, {"dry_run": True, "planned": plan, "skipped": results})
        return EXIT_OK
    confirm_or_exit(args, f"批量流转 {len(plan)} 条 → {args.to}")
    for item in plan:
        payload = {"issue": {"status_id": item["status_id"], **item.get("extra", {})}}
        if args.note:
            payload["issue"]["notes"] = args.note
        try:
            client.request("PUT", f"/issues/{item['id']}.json", body=payload)
            results.append({"id": item["id"], "ok": True, "from": item["from"],
                            "to_status_id": item["status_id"]})
        except RedmineError as e:
            results.append({"id": item["id"], "ok": False, "code": e.code,
                            "message": e.message})
    failed = [r for r in results if r.get("ok") is False]
    emit(args, results, {"total": len(ids), "updated": len(plan) - len(failed),
                         "failed": len(failed)})
    if failed:
        raise RedmineError("BATCH_PARTIAL", f"{len(failed)} 条流转失败",
                           hint="看 data 里的 code/message；失败的修正后可单独重试",
                           exit_code=errmod.EXIT_INVALID)
    return EXIT_OK
def cmd_issue_subtask(args) -> int:
    client, cfg = make_client(args)
    if not args.parent:
        raise RedmineError("MISSING_PARENT", "issue subtask 需要 --parent", exit_code=EXIT_USAGE)
    if not args.subject:
        raise RedmineError("MISSING_SUBJECT", "issue subtask 需要 --subject", exit_code=EXIT_USAGE)
    project_id = args.project
    if not project_id:
        # 未指定项目时继承父任务的项目（服务端必填 project_id）
        t0 = time.time()
        parent = client.get(f"/issues/{args.parent}.json") or {}
        audit_call(args, client, "GET", f"/issues/{args.parent}.json", t0=t0)
        parent_issue = parent.get("issue") or {}
        project_id = (parent_issue.get("project") or {}).get("id")
        if not project_id:
            raise RedmineError("PROJECT_REQUIRED",
                               "无法从父任务推断项目，请显式传 --project",
                               exit_code=EXIT_USAGE)
    if getattr(args, "assignee", None):
        args.assignee = _norm_assignee(client, args.assignee, project_id)
    payload = {"issue": {"project_id": project_id, "subject": args.subject,
                         "parent_issue_id": args.parent}}
    if args.tracker:
        payload["issue"]["tracker_id"] = args.tracker
    if args.assignee:
        payload["issue"]["assigned_to_id"] = args.assignee
    if args.desc:
        payload["issue"]["description"] = args.desc
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "POST", "path": "/issues.json",
                    "payload": payload})
        audit_call(args, client, "POST", "/issues.json", ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"为 #{args.parent} 创建子任务「{args.subject}」")
    t0 = time.time()
    data = client.request("POST", "/issues.json", body=payload)
    audit_call(args, client, "POST", "/issues.json", t0=t0)
    created = (data or {}).get("issue", {})
    emit(args, {"id": created.get("id"), "parent": args.parent,
                "subject": created.get("subject")})
    return EXIT_OK
def _issue_brief(client, args, issue_id, include="allowed_statuses"):
    t0 = time.time()
    data = client.get(f"/issues/{issue_id}.json", {"include": include})
    audit_call(args, client, "GET", f"/issues/{issue_id}.json", {"include": include}, t0=t0)
    return (data or {}).get("issue", {}) or {}
def _apply_status(client, args, issue_id, status_id, note=None):
    payload: dict = {"issue": {"status_id": status_id}}
    if note:
        payload["issue"]["notes"] = note
    path = f"/issues/{issue_id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path, "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"#{issue_id} 状态改为 {status_id}")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"updated": issue_id, "status_id": status_id})
    return EXIT_OK
def _target_status(client, args, issue, want_closed: bool, explicit=None):
    """在 allowed_statuses 里挑目标状态：显式指定优先，否则取第一个 is_closed 匹配的。"""
    allowed = issue.get("allowed_statuses") or []
    if not allowed:
        raise RedmineError(
            "TRANSITION_NOT_ALLOWED",
            f"服务端没有返回可流转状态（可能无权限或工作流限制）",
            hint="查看可用状态: rmx meta statuses --json；或检查角色-工作流配置",
            exit_code=errmod.EXIT_INVALID)
    if explicit not in (None, ""):
        sid = resolvelib._pick("状态", str(explicit), allowed)
        return sid
    pool = [s for s in allowed if bool(s.get("is_closed")) == want_closed]
    # 同名语义优先：关闭优先 已关闭/关闭/Closed/已完成，重开优先 新建/进行中/Reopened，
    # 避免把「已拒绝/Rejected」这类状态当成常规关闭目标。
    prefer = (["已关闭", "关闭", "Closed", "已完成", "Done"] if want_closed
              else ["新建", "New", "进行中", "In Progress", "Reopened", "重新打开"])
    if pool:
        pool.sort(key=lambda s: next((i for i, n in enumerate(prefer)
                                      if str(s.get("name", "")).lower() == n.lower()),
                                     len(prefer)))
    if not pool:
        raise RedmineError(
            "TRANSITION_NOT_ALLOWED",
            f"工作流里没有{'关闭' if want_closed else '重新打开'}可用的目标状态",
            hint=f"可去: {[s.get('name') for s in allowed]}", exit_code=errmod.EXIT_INVALID)
    return pool[0].get("id")
def cmd_issue_close(args) -> int:
    client, cfg = make_client(args)
    issue = _issue_brief(client, args, args.id)
    sid = _target_status(client, args, issue, True, args.status)
    return _apply_status(client, args, args.id, sid, args.note)
def cmd_issue_reopen(args) -> int:
    client, cfg = make_client(args)
    issue = _issue_brief(client, args, args.id)
    sid = _target_status(client, args, issue, False, args.status)
    return _apply_status(client, args, args.id, sid, args.note)
def cmd_issue_assign(args) -> int:
    client, cfg = make_client(args)
    issue = _issue_brief(client, args, args.id, include="")
    project_id = (issue.get("project") or {}).get("id")
    uid = resolvelib.resolve_user(client, args.assignee, project_id)
    payload: dict = {"issue": {"assigned_to_id": uid}}
    if args.note:
        payload["issue"]["notes"] = args.note
    path = f"/issues/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path, "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"#{args.id} 指派给 {args.assignee}（id={uid}）")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"updated": args.id, "assigned_to_id": uid})
    return EXIT_OK
def cmd_issue_comment(args) -> int:
    client, cfg = make_client(args)
    payload = {"issue": {"notes": args.note}}
    if args.private:
        payload["issue"]["private_notes"] = True
    path = f"/issues/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path, "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"给 #{args.id} 加备注（{len(args.note)} 字）")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"updated": args.id, "commented": True, "private": bool(args.private)})
    return EXIT_OK
