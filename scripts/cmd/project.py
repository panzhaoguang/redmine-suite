# -*- coding: utf-8 -*-
"""rmx cmd/project.py — 身份与项目：me、project list/show/info/update/members/versions。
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
from lib.client import RedmineClient
from lib.errors import EXIT_CONFIRM, RedmineError
from lib.secrets import backend_name, remove_credential, save_credential
from lib.cli import (
    EXIT_OK,
    EXIT_USAGE,
    audit_call,
    confirm_or_exit,
    emit,
    make_client,
    meta_with_warnings,
)

def cmd_me(args) -> int:
    """当前身份。默认只回摘要：管理员身份下的 /users/current.json 会带回 api_key
    与全部 memberships，整包打印既费 token 又是凭据泄露面（输出层另有脱敏兜底）。"""
    client, cfg = make_client(args)
    t0 = time.time()
    me = client.whoami()
    audit_call(args, client, "GET", "/users/current.json", t0=t0)
    if getattr(args, "full", False):
        emit(args, me)
        return EXIT_OK
    memberships = me.get("memberships") or []
    emit(args, {
        "id": me.get("id"),
        "login": me.get("login"),
        "name": f"{me.get('lastname') or ''}{me.get('firstname') or ''}".strip() or None,
        "mail": me.get("mail"),
        "admin": bool(me.get("admin")),
        "status": me.get("status"),
        "memberships": len(memberships),
    })
    return EXIT_OK
PROJECT_LIST_FIELDS = ["id", "identifier", "name", "status", "parent", "updated_on"]
PLIST_TTL = 3600
PLIST_KIND = "projectlist"


def _plist_path(client) -> Path:
    return resolvelib._cache_file(client, PLIST_KIND)


def cmd_project_list(args) -> int:
    """项目列表。结果按「参数组合」缓存 1 小时，Agent 可直接 Read 缓存文件。"""
    client, cfg = make_client(args)
    params = {}
    if args.status:
        params["status"] = args.status
    include = args.include or ""
    if include:
        params["include"] = include
    key = {"status": args.status or None, "include": include,
           "all": bool(getattr(args, "all", False)), "limit": args.limit or 25}
    path = _plist_path(client)
    projects = None
    meta = None
    cache_info = {"hit": False, "path": str(path), "ttl_s": PLIST_TTL}
    if not getattr(args, "refresh", False):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("v") == 2 and raw.get("key") == key:
                age = int(time.time() - (raw.get("ts") or 0))
                if age <= PLIST_TTL:
                    projects = raw.get("items") or []
                    meta = dict(raw.get("meta") or {})
                    cache_info = {"hit": True, "age_s": age, "path": str(path), "ttl_s": PLIST_TTL}
        except (OSError, ValueError):
            pass
    if projects is None:
        t0 = time.time()
        if getattr(args, "all", False):
            projects, meta = client.get_all("/projects.json", params)
        else:
            # 默认一页：项目少时也够用，项目多时不至于把 100KB 嵌套对象灌进上下文
            params["limit"] = args.limit or 25
            data = client.get("/projects.json", params) or {}
            projects = data.get("projects", [])
            meta = {"total": data.get("total_count"), "returned": len(projects)}
        audit_call(args, client, "GET", "/projects.json", params, t0=t0)
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"v": 2, "ts": int(time.time()), "key": key,
                                       "meta": meta, "items": projects},
                                      ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass
        if getattr(args, "all", False):
            # 列表全量同时喂给按名字解析用的 project 缓存，省一次请求
            resolvelib._store_cached(client, "project", projects)
        cache_info = dict(cache_info, hit=False, saved=True)
    if not getattr(args, "full", False):
        projects = output.restrict_fields(projects, PROJECT_LIST_FIELDS)
        meta = dict(meta, summary_projection=True, fields=PROJECT_LIST_FIELDS)
    meta = dict(meta, cache=cache_info)
    meta = meta_with_warnings(meta, [])
    emit(args, projects, meta, md=_md_projects(projects) if args.md else None)
    return EXIT_OK
def _md_projects(projects) -> str:
    rows = [[p.get("id"), p.get("identifier"), p.get("name"),
             "公开" if p.get("is_public") else "私有",
             (p.get("created_on") or "")[:10]] for p in projects]
    return output.md_table(["ID", "identifier", "名称", "可见性", "创建"], rows, "项目列表")
def cmd_project_show(args) -> int:
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.id)
    params = {"include": args.include} if args.include else None
    t0 = time.time()
    data = client.get(f"/projects/{pid}.json", params)
    audit_call(args, client, "GET", f"/projects/{pid}.json", params, t0=t0)
    emit(args, (data or {}).get("project", data))
    return EXIT_OK
def cmd_project_info(args) -> int:
    """项目配置包（基础信息/跟踪器/模块/分类/成员/版本），缓存 1h，--refresh 强制重取。"""
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.id)
    bundle = resolvelib.project_bundle(client, pid)
    if getattr(args, "section", None):
        sec = args.section
        if sec not in ("trackers", "modules", "categories", "members", "versions", "basic"):
            raise RedmineError("BAD_SECTION", f"没有这一段: {sec}",
                               hint="可选: basic/trackers/modules/categories/members/versions",
                               exit_code=EXIT_USAGE)
        payload = ({"id": bundle["id"], "identifier": bundle["identifier"],
                    "name": bundle["name"], "status": bundle["status"],
                    "parent": bundle["parent"], "updated_on": bundle["updated_on"]}
                   if sec == "basic" else bundle[sec])
        emit(args, payload)
        return EXIT_OK
    emit(args, bundle)
    return EXIT_OK
def cmd_project_update(args) -> int:
    """修改项目基本信息（PUT /projects/:id.json）。需要管理权限，无权限时报错并提示。"""
    te: dict = {}
    if args.name:
        te["name"] = args.name
    if args.desc is not None:
        te["description"] = args.desc
    if args.is_public is not None:
        te["is_public"] = args.is_public
    if args.inherit_members is not None:
        te["inherit_members"] = args.inherit_members
    if not te:
        raise RedmineError("NOTHING_TO_UPDATE",
                           "未指定任何要修改的字段（--name/--desc/--is-public/--inherit-members）",
                           exit_code=EXIT_USAGE)
    client, cfg = make_client(args)
    # 先取原值做预览（404/无权限在这里暴露）
    t0 = time.time()
    cur = client.get(f"/projects/{args.id}.json")
    audit_call(args, client, "GET", f"/projects/{args.id}.json", t0=t0)
    cur_p = (cur or {}).get("project", {})

    path = f"/projects/{args.id}.json"
    payload = {"project": te}
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path,
                   "current": {k: cur_p.get(k) for k in ("name", "description", "is_public")},
                   "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    changes = "; ".join(f"{k}: {cur_p.get(k)!r} → {v!r}" for k, v in te.items())
    confirm_or_exit(args, f"修改项目 #{args.id}（{changes}）")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    resolvelib.invalidate(client, "project")   # 名称可能变了，解析缓存立刻失效
    emit(args, {"id": args.id, "updated": te})
    return EXIT_OK
def cmd_project_members(args) -> int:
    client, cfg = make_client(args)
    args.id = resolvelib.resolve_project(client, args.id)
    warnings = []
    t0 = time.time()
    cached = resolvelib.project_bundle(client, args.id)["members"]
    audit_call(args, client, "GET", f"/projects/{args.id}/memberships.json", t0=t0)
    out_rows = []
    for m in cached:
        out_rows.append({
            "membership_id": m.get("membership_id"),
            "user_id": m.get("id"),
            "name": m.get("name") or f"#{m.get('id')}",
            "type": m.get("type") or "user",
            "roles": list(dict.fromkeys(m.get("roles") or [])),
            "inherited": m.get("inherited") or [],
        })
    # 需要更多用户属性时才试 /users.json（大概率 403）
    if args.with_users:
        try:
            client.get("/users.json", {"limit": 1})
            warnings.append("/users.json 可访问（管理员）")
        except RedmineError:
            warnings.append("/users.json 不可访问（非管理员），成员信息来自 memberships.json 降级")
    emit(args, out_rows,
         meta_with_warnings({"total": len(out_rows)}, warnings),
         md=output.md_table(["membership", "user", "姓名", "类型", "角色"],
                            [[r["membership_id"], r["user_id"], r["name"], r["type"],
                              ",".join(r["roles"])] for r in out_rows], "项目成员") if args.md else None)
    return EXIT_OK
def cmd_project_versions(args) -> int:
    client, cfg = make_client(args)
    args.id = resolvelib.resolve_project(client, args.id)
    params = {}
    if args.status:
        params["status"] = args.status
    t0 = time.time()
    data = client.get(f"/projects/{args.id}/versions.json", params)
    audit_call(args, client, "GET", f"/projects/{args.id}/versions.json", params, t0=t0)
    versions = (data or {}).get("versions", [])
    rows = []
    for v in versions:
        est = num.parse_hours(v.get("estimated_hours"))
        spent = num.parse_hours(v.get("spent_hours"))
        rows.append({
            "id": v.get("id"), "name": v.get("name"), "status": v.get("status"),
            "due_date": v.get("due_date"), "sharing": v.get("sharing"),
            "estimated_hours": est, "spent_hours": spent,
            "description": v.get("description"),
        })
    emit(args, rows,
         md=output.md_table(["ID", "版本", "状态", "到期", "预估", "已用"],
                            [[r["id"], r["name"], r["status"], r["due_date"],
                              num.fmt_hours(r["estimated_hours"]),
                              num.fmt_hours(r["spent_hours"])] for r in rows], "版本/里程碑") if args.md else None)
    return EXIT_OK
