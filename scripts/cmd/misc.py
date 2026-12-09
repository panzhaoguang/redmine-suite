# -*- coding: utf-8 -*-
"""rmx cmd/misc.py — 附件、搜索、wiki、resolve、cache、query、meta、raw。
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

from lib import audit, config as cfglib, errors as errmod, jq as jqlib, num, output, tz as tzlib
from lib import profile as profilelib, resolve as resolvelib, rules as ruleslib
from lib import workflow as workflowlib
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
)

def _fmt_size(n) -> str:
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n/1:.1f}{unit}"
        n /= 1024.0
    return f"{n}B"
def cmd_attachment_get(args) -> int:
    client, cfg = make_client(args)
    t0 = time.time()
    data = client.get(f"/attachments/{args.id}.json")
    audit_call(args, client, "GET", f"/attachments/{args.id}.json", t0=t0)
    a = (data or {}).get("attachment", {}) or {}
    emit(args, {"id": a.get("id"), "filename": a.get("filename"),
                "filesize": a.get("filesize"), "size": _fmt_size(a.get("filesize")),
                "content_type": a.get("content_type"),
                "author": output.pick(a, "author", "name"),
                "created_on": a.get("created_on"),
                "description": a.get("description"),
                "content_url": a.get("content_url")})
def cmd_attachment_download(args) -> int:
    client, cfg = make_client(args)
    t0 = time.time()
    data = client.get(f"/attachments/{args.id}.json")
    audit_call(args, client, "GET", f"/attachments/{args.id}.json", t0=t0)
    a = (data or {}).get("attachment", {}) or {}
    url = a.get("content_url")
    if not url:
        raise RedmineError("NO_CONTENT_URL", "该附件没有 content_url，无法下载",
                           exit_code=errmod.EXIT_INVALID)
    filename = a.get("filename") or f"attachment-{args.id}"
    if str(filename).startswith(".") and not args.allow_hidden:
        raise RedmineError("HIDDEN_FILENAME",
                           f"拒绝保存隐藏文件名: {filename}",
                           hint="确实需要就加 --allow-hidden，或用 --path 指定路径",
                           exit_code=EXIT_USAGE)
    if args.path == "-" and (getattr(args, "jq", None) or getattr(args, "fields", None)):
        raise RedmineError(
            "BINARY_STDOUT_CONFLICT",
            "--path - 会把文件字节直接写到 stdout，不能同时用 --jq/--fields",
            hint="先落盘再处理：attachments download <id> -d <目录>；或去掉 --jq", exit_code=EXIT_USAGE)
    if args.path == "-":
        # 流到 stdout，供管道/二进制消费
        buf = sys.stdout.buffer
        req = client.request  # 复用认证：直接走 download 到临时文件过大，这里用 urllib
        import tempfile
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        try:
            n = client.download(url, tmp.name)
            with open(tmp.name, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    buf.write(chunk)
        finally:
            os.unlink(tmp.name)
        print(f"已下载 {n} 字节 → stdout", file=sys.stderr)
        return EXIT_OK
    if args.path:
        dest = Path(os.path.expanduser(args.path))
    else:
        dest = Path(os.path.expanduser(args.dir or ".")) / filename
    if dest.parent and not dest.parent.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and not args.clobber:
        raise RedmineError("ALREADY_EXISTS", f"目标文件已存在: {dest}",
                           hint="加 --clobber 覆盖，或换 --path", exit_code=EXIT_USAGE)
    n = client.download(url, dest)
    audit_call(args, client, "GET", url, t0=t0)
    emit(args, {"saved": str(dest), "bytes": n, "filename": filename})
def cmd_attachment_upload(args) -> int:
    client, cfg = make_client(args)
    f = Path(os.path.expanduser(args.file))
    if not f.exists():
        raise RedmineError("FILE_NOT_FOUND", f"文件不存在: {f}", exit_code=EXIT_USAGE)
    t0 = time.time()
    up = client.upload(str(f), filename=args.filename, content_type=args.content_type)
    audit_call(args, client, "POST", "/uploads.json", t0=t0)
    emit(args, {"token": up.get("token"), "filename": up.get("filename"),
                "bytes": f.stat().st_size,
                "next": "用 rmx issue attach <issue-id> --file <本地文件> 一步完成上传+关联"})
def cmd_attachment_delete(args) -> int:
    client, cfg = make_client(args)
    path = f"/attachments/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "DELETE", "path": path})
        audit_call(args, client, "DELETE", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"删除附件 #{args.id}（不可恢复）")
    t0 = time.time()
    client.request("DELETE", path)
    audit_call(args, client, "DELETE", path, t0=t0)
    emit(args, {"deleted": args.id})
def cmd_issue_attach(args) -> int:
    """上传本地文件并关联到 issue（POST /uploads.json → PUT /issues/:id.json）。"""
    client, cfg = make_client(args)
    files = args.file or []
    if not files:
        raise RedmineError("MISSING_FILE", "issue attach 需要 --file", exit_code=EXIT_USAGE)
    plan = [{"file": str(Path(os.path.expanduser(f))),
             "exists": Path(os.path.expanduser(f)).exists()} for f in files]
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "POST+PUT",
                    "path": f"/issues/{args.id}.json", "files": plan})
        return EXIT_OK
    for item in plan:
        if not item["exists"]:
            raise RedmineError("FILE_NOT_FOUND", f"文件不存在: {item['file']}",
                               exit_code=EXIT_USAGE)
    confirm_or_exit(args, f"给 #{args.id} 上传 {len(files)} 个附件")
    uploads = []
    t0 = time.time()
    for f in files:
        up = client.upload(f, content_type=args.content_type)
        uploads.append({"token": up.get("token"), "filename": up.get("filename"),
                        "content_type": args.content_type})
    client.request("PUT", f"/issues/{args.id}.json", body={"issue": {"uploads": uploads}})
    audit_call(args, client, "PUT", f"/issues/{args.id}.json", t0=t0)
    emit(args, {"issue": args.id, "attached": [u["filename"] for u in uploads]})
def cmd_issue_delete(args) -> int:
    client, cfg = make_client(args)
    path = f"/issues/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "DELETE", "path": path})
        audit_call(args, client, "DELETE", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"删除问题 #{args.id}（及子任务关联，不可恢复）")
    t0 = time.time()
    client.request("DELETE", path)
    audit_call(args, client, "DELETE", path, t0=t0)
    emit(args, {"deleted": args.id, "type": "issue"})
def cmd_time_delete(args) -> int:
    client, cfg = make_client(args)
    path = f"/time_entries/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "DELETE", "path": path})
        audit_call(args, client, "DELETE", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"删除耗时 #{args.id}（不可恢复）")
    t0 = time.time()
    client.request("DELETE", path)
    audit_call(args, client, "DELETE", path, t0=t0)
    emit(args, {"deleted": args.id, "type": "time_entry"})
def cmd_search(args) -> int:
    client, cfg = make_client(args)
    params = {"q": args.query, "limit": args.limit or 25}
    if args.scope:
        params["scope"] = args.scope
    if args.project:
        params["project_id"] = resolvelib.resolve_project(client, args.project)
    if args.offset:
        params["offset"] = args.offset
    t0 = time.time()
    data = client.get("/search.json", params) or {}
    audit_call(args, client, "GET", "/search.json", params, t0=t0)
    rows = []
    for r in data.get("results", []) or []:
        rows.append({"type": r.get("type"), "id": r.get("id"), "title": r.get("title"),
                     "url": r.get("url"), "datetime": r.get("datetime"),
                     "description": r.get("description")})
    meta = {"total": data.get("total_count"), "returned": len(rows),
            "offset": data.get("offset"), "limit": data.get("limit")}
    emit(args, rows, meta,
         md=output.md_table(["类型", "ID", "标题", "时间"],
                            [[r["type"], r["id"], r["title"], r["datetime"]] for r in rows],
                            f"搜索: {args.query}") if args.md else None)
def _wiki_404(e: RedmineError, what: str) -> RedmineError:
    if getattr(e, "status", None) != 404:
        return e
    return RedmineError(
        "WIKI_NOT_FOUND", f"{what}不存在或该项目未启用 Wiki 模块",
        hint="确认项目「模块」里勾选了 Wiki；页面标题要区分大小写，"
             "用 rmx wiki list <project> 查看已有页面",
        status=404, exit_code=errmod.EXIT_FORBIDDEN)
def cmd_wiki_list(args) -> int:
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.project)
    t0 = time.time()
    try:
        data = client.get(f"/projects/{pid}/wiki/index.json") or {}
    except RedmineError as e:
        raise _wiki_404(e, f"项目 {pid} 的 wiki 索引") from None
    audit_call(args, client, "GET", f"/projects/{pid}/wiki/index.json", t0=t0)
    pages = data.get("wiki_pages", []) or []
    rows = [{"title": p.get("title"), "version": p.get("version"),
             "parent": output.pick(p, "parent", "title"),
             "updated_on": p.get("updated_on")} for p in pages]
    emit(args, rows, None,
         md=output.md_table(["标题", "版本", "父页面", "更新"],
                            [[r["title"], r["version"], r["parent"], r["updated_on"]]
                             for r in rows], "Wiki 页面") if args.md else None)
def _wiki_path(pid, title):
    from urllib.parse import quote
    return f"/projects/{pid}/wiki/{quote(str(title), safe='')}.json"
def cmd_wiki_show(args) -> int:
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.project)
    path = _wiki_path(pid, args.title)
    t0 = time.time()
    try:
        data = client.get(path) or {}
    except RedmineError as e:
        raise _wiki_404(e, f"wiki 页面「{args.title}」") from None
    audit_call(args, client, "GET", path, t0=t0)
    page = data.get("wiki_page", {}) or {}
    emit(args, {"title": page.get("title"), "version": page.get("version"),
                "parent": output.pick(page, "parent", "title"),
                "author": output.pick(page, "author", "name"),
                "updated_on": page.get("updated_on"), "text": page.get("text")})
def cmd_wiki_save(args) -> int:
    text = args.text
    if args.text_file:
        text = Path(os.path.expanduser(args.text_file)).read_text(encoding="utf-8")
    elif args.text_stdin:
        text = sys.stdin.read()
    if text is None:
        raise RedmineError("MISSING_TEXT", "wiki save 需要 --text / --text-file / --text-stdin",
                           exit_code=EXIT_USAGE)
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.project)
    path = _wiki_path(pid, args.title)
    payload = {"wiki_page": {"text": text}}
    if args.comments:
        payload["wiki_page"]["comments"] = args.comments
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT|POST", "path": path,
                    "text_chars": len(text)})
        return EXIT_OK
    confirm_or_exit(args, f"写入 wiki「{args.title}」（{len(text)} 字）")
    t0 = time.time()
    try:
        client.request("PUT", path, body=payload)
        method = "PUT"
    except RedmineError as e:
        if e.status != 404:
            raise
        client.request("POST", f"/projects/{pid}/wiki.json", body=payload)
        method = "POST"
    audit_call(args, client, method, path, t0=t0)
    emit(args, {"saved": args.title, "method": method, "chars": len(text)})
def cmd_wiki_delete(args) -> int:
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.project)
    path = _wiki_path(pid, args.title)
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "DELETE", "path": path})
        return EXIT_OK
    confirm_or_exit(args, f"删除 wiki「{args.title}」（不可恢复）")
    t0 = time.time()
    client.request("DELETE", path)
    audit_call(args, client, "DELETE", path, t0=t0)
    emit(args, {"deleted": args.title})
def cmd_resolve(args) -> int:
    """名称 → id 的最小输出：只回 {kind,id,name}，避免为了一个 id 拉整张表。"""
    client, cfg = make_client(args)
    kind, value = args.kind, args.value
    if kind == "project":
        rid = resolvelib.resolve_project(client, value)
        name = next((p.get("name") for p in resolvelib.project_items(client)
                     if p.get("id") == rid), None)
    elif kind == "user":
        pid = resolvelib.resolve_project(client, args.project) if args.project else None
        rid = resolvelib.resolve_user(client, value, pid)
        name = None
        try:
            pool = (resolvelib.members_items(client, pid) if pid
                    else resolvelib.user_items(client))
            name = next((u.get("name") for u in pool if u.get("id") == rid), None)
        except RedmineError:
            pass
    elif kind == "group":
        rid = resolvelib.resolve_group(client, value)
        name = next((g.get("name") for g in resolvelib.group_items(client)
                     if g.get("id") == rid), None)
    elif kind == "query":
        pid = resolvelib.resolve_project(client, args.project) if args.project else None
        rid = resolvelib.resolve_query(client, value, pid)
        name = next((q.get("name") for q in resolvelib.query_items(client, pid)
                     if q.get("id") == rid), None)
    else:
        raise RedmineError("BAD_RESOLVE_KIND", f"不支持的类型: {kind}",
                           hint="可用: project / user / group / query",
                           exit_code=EXIT_USAGE)
    emit(args, {"kind": kind, "id": rid, "name": name})
    return EXIT_OK
def cmd_cache(args) -> int:
    client, cfg = make_client(args)
    if args.cache_cmd == "path":
        print(str(resolvelib.cache_dir(client)))
        return EXIT_OK
    if args.cache_cmd == "sync":
        only = [k.strip() for k in (args.only or "").split(",") if k.strip()]
        unknown = [k for k in only if k not in resolvelib.CACHE_KINDS]
        if unknown:
            raise RedmineError("UNKNOWN_CACHE_KIND", f"未知缓存类型: {unknown}",
                               hint=f"可用: {list(resolvelib.CACHE_KINDS)}",
                               exit_code=EXIT_USAGE)
        results = resolvelib.sync_cache(client, only or None,
                                        if_stale=bool(getattr(args, "if_stale", False)))
        ok = all(r.get("ok") for r in results)
        emit(args, results, {"synced": sum(1 for r in results if r.get("ok")),
                             "failed": sum(1 for r in results if not r.get("ok"))},
             md=output.md_table(["类型", "结果", "条数", "路径"],
                                [[r["kind"], "ok" if r.get("ok") else r.get("error"),
                                  r.get("count", "-"), r.get("path", "-")] for r in results],
                                "缓存同步") if args.md else None)
        return EXIT_OK if ok else EXIT_OK
    # status
    rows = resolvelib.cache_entries(client)
    emit(args, rows, {"dir": str(resolvelib.cache_dir(client))},
         md=output.md_table(["类型", "条数", "年龄", "rmx 取数", "Agent 可读", "路径"],
                            [[r["kind"], r["count"] if r["count"] is not None else "-",
                              f"{r['age_s']}s" if r["age_s"] is not None else "-",
                              "需重取" if r["stale"] else "新鲜",
                              "过期" if r["agent_stale"] else f"{int(r['agent_ttl_s']/86400)}天内可用",
                              r["path"]]
                             for r in rows], "本地缓存") if args.md else None)
    return EXIT_OK
def cmd_query_list(args) -> int:
    client, cfg = make_client(args)
    pid = None
    if args.project:
        pid = resolvelib.resolve_project(client, args.project)
    t0 = time.time()
    items = resolvelib.list_queries(client, pid)
    audit_call(args, client, "GET", "/queries.json", t0=t0)
    rows = [{"id": q.get("id"), "name": q.get("name"),
             "is_public": q.get("is_public"), "project_id": q.get("project_id")}
            for q in items]
    emit(args, rows, {"total": len(rows)},
         md=output.md_table(["ID", "名称", "公开", "项目"],
                            [[r["id"], r["name"], "是" if r["is_public"] else "否",
                              r["project_id"] or "全局"] for r in rows],
                            "已存查询") if args.md else None)
    return EXIT_OK
def cmd_meta(args) -> int:
    client, cfg = make_client(args)
    if getattr(args, "meta_kind", None) == "workflow":
        snap = workflowlib.snapshot(client, getattr(args, "tracker", None))
        rows = []
        for e in snap["edges"]:
            rows.append([e["tracker"]["name"], e["from"]["name"],
                         "、".join(t["name"] for t in e["to"]) or "（无）",
                         "过期" if e.get("stale") else "新"])
        emit(args, snap,
             md=output.md_table(["跟踪器", "当前状态", "可流转到", "新鲜度"], rows,
                                "工作流（观测）") if args.md else None)
        return EXIT_OK
    if getattr(args, "meta_kind", None) == "timezone":
        snap = tzlib.status(cfg)
        emit(args, snap,
             md=output.md_table(
                 ["项", "值"],
                 [["客户端时区", f"{snap['client']['name']} ({snap['client']['offset']})"],
                  ["客户端今天", snap["client"]["today"]],
                  ["服务器时区", snap["server"]["offset"] or "未记录"],
                  ["服务器时区来源", snap["server"]["source"]],
                  ["服务器今天", snap["server"]["today"]],
                  ["服务器日期来源", snap["server"]["today_source"]],
                  ["是否同日", "是" if snap["same_day"] else "否"]],
                 "时区口径") if args.md else None)
        return EXIT_OK
    endpoints = {
        "statuses": ("/issue_statuses.json", "issue_statuses"),
        "trackers": ("/trackers.json", "trackers"),
        "priorities": ("/enumerations/issue_priorities.json", "issue_priorities"),
        "activities": ("/enumerations/time_entry_activities.json", "time_entry_activities"),
    }
    if args.meta_cmd not in endpoints:
        raise RedmineError("BAD_META", "meta 支持 statuses/trackers/priorities/activities",
                           exit_code=EXIT_USAGE)
    path, key = endpoints[args.meta_cmd]
    if getattr(args, "refresh", False):
        kind_map = {"statuses": "status", "trackers": "tracker",
                    "priorities": "priority", "activities": "activity"}
        resolvelib.enum_items(client, kind_map[args.meta_cmd], refresh=True)
    t0 = time.time()
    data = client.get(path)
    audit_call(args, client, "GET", path, t0=t0)
    items = (data or {}).get(key, [])
    emit(args, items,
         md=output.md_table(["ID", "名称"],
                            [[i.get("id"), i.get("name")] for i in items],
                            args.meta_cmd) if args.md else None)
    return EXIT_OK
def cmd_rules(args) -> int:
    """必填规则：show / init / path / personal。

    企业层 `rules.json` 是基线，个人层 `rules.personal.json` 追加/覆盖。
    `init` 会顺带把企业自定义信息（状态/类型/活动/自定义字段/查询）抓成本地快照，
    之后 7 天内直接用，不必反复请求。
    """
    sub = getattr(args, "rules_cmd", None)
    if sub == "path":
        emit(args, {"enterprise": str(ruleslib.path()),
                    "personal": str(ruleslib.personal_path()),
                    "cache_dir": str(profilelib._path())})
        return EXIT_OK
    if sub in ("init", "personal"):
        force = bool(getattr(args, "force", False))
        if sub == "personal":
            p, written = ruleslib.save_personal(force=force)
            emit(args, {"path": str(p), "written": written,
                        "template": ruleslib.load_personal()},
                 {"warnings": [] if written else ["已存在个人规则，未覆盖；要重建加 --force"]},
                 md=output.md_table(["项", "值"],
                                    [["路径", str(p)], ["是否新写", "是" if written else "否"],
                                     ["说明", "改这个文件即可，个人层只做追加/覆盖"]],
                                    "个人规则") if args.md else None)
            return EXIT_OK
        p, written = ruleslib.save_defaults(force=force)
        personal_path, personal_written = None, False
        if not getattr(args, "no_personal", False):
            personal_path, personal_written = ruleslib.save_personal(force=False)
        # 顺手取一份企业自定义信息（离线/未配置时跳过，不影响规则写入）
        prof, warn = None, []
        if not getattr(args, "offline", False):
            try:
                client, _cfg = make_client(args)
                snap = profilelib.refresh(client)
                prof = {"path": snap["path"], "counts": snap["counts"]}
            except Exception as e:      # 没网/没凭据不该阻断规则初始化
                warn.append(f"企业信息快照未取（{type(e).__name__}: {e}）；稍后 `rmx profile refresh`")
        try:
            loaded = ruleslib.load()
        except ValueError as e:
            raise RedmineError("RULES_INVALID", str(e), exit_code=EXIT_USAGE) from None
        emit(args, {"path": str(p), "written": written,
                    "personal_path": str(personal_path) if personal_path else None,
                    "personal_written": personal_written,
                    "rules": loaded, "profile": prof},
             {"warnings": ([] if written else ["已存在 rules.json，未覆盖；要重建加 --force"]) + warn},
             md=output.md_table(["项", "值"],
                                [["企业规则", str(p)],
                                 ["个人规则", (str(personal_path) if personal_path
                                              else "未创建（--no-personal）")],
                                 ["是否新写", "是" if written else "否"],
                                 ["个人层", "新建模板" if personal_written
                                  else ("已存在，保持原样" if personal_path else "跳过")],
                                 ["企业信息快照", (prof or {}).get("path", "未取")],
                                 ["快照条数", str((prof or {}).get("counts") or "-")]],
                                "规则初始化") if args.md else None)
        return EXIT_OK
    try:
        info = ruleslib.describe()
    except ValueError as e:
        raise RedmineError("RULES_INVALID", str(e),
                           hint=f"修好 JSON 或删除 {ruleslib.path()} / "
                                f"{ruleslib.personal_path()} 关闭本地预校验",
                           exit_code=EXIT_USAGE) from None
    if not info["active"]:
        emit(args, {"configured": False, "path": str(ruleslib.path()),
                    "hint": "未配置，跳过本地预校验；需要本实例规则执行 rmx rules init"},
             {"warnings": ["rules.json 不存在：不做本地必填校验"]})
        return EXIT_OK
    _c = None
    try:
        _c, _cfg = make_client(args)
    except Exception:
        pass
    prof = profilelib.status(_c)
    active = info["active"]
    data = {"configured": True, **info, "profile": prof}
    warnings = []
    if prof.get("configured") and prof.get("stale"):
        warnings.append(f"缓存最旧一份已 {prof.get('oldest_days')} 天（Agent 阈值 "
                        f"{prof.get('agent_ttl_days')} 天），执行 rmx profile refresh")
    if not prof.get("configured"):
        warnings.append("企业信息缓存不全，执行 rmx profile refresh")
    # 规则里的状态/跟踪器/字段 id 与缓存对一遍，避免管理员改名后规则静默失效
    try:
        if _c is None:
            _c, _cg = make_client(args)
        _issues = ruleslib.validate_against_cache(
            active,
            resolvelib.enum_items(_c, "status"),
            resolvelib.enum_items(_c, "tracker"),
            resolvelib.enum_items(_c, "custom_field"))
    except Exception:
        _issues = []
    for it in _issues:
        warnings.append(it["message"])
    data["rule_issues"] = _issues
    labels = (active or {}).get("labels") or {}
    rows = []
    for key in ((active.get("time_log") or {}).get("require") or []):
        rows.append(["工时必填", labels.get(key, key), info["origin"].get(f"time_log.{key}", "enterprise")])
    for st, rule in (active.get("transitions") or {}).items():
        for key in rule.get("require") or []:
            rows.append([f"改「{st}」必填", labels.get(key, key),
                         info["origin"].get(f"transitions.{st}.{key}", "enterprise")])
        for tn, trule in (rule.get("trackers") or {}).items():
            target = "全部跟踪器" if tn == "*" else tn
            for key in (trule.get("require") or []):
                rows.append([f"改「{st}」·{target} 覆盖", labels.get(key, key),
                             info["origin"].get(f"transitions.{st}·{tn}.{key}", "enterprise")])
            for key in (trule.get("extra_require") or []):
                rows.append([f"改「{st}」·{target} 追加", labels.get(key, key),
                             info["origin"].get(f"transitions.{st}·{tn}.{key}", "enterprise")])
    for k, v in (active.get("limits") or {}).items():
        rows.append(["上限", f"{k} = {v}", info["origin"].get(f"limits.{k}", "enterprise")])
    emit(args, data, {"warnings": warnings},
         md=output.md_table(["类别", "项", "来源"], rows, "生效规则") if args.md else None)
    return EXIT_OK

def _ident_txt(args) -> str:
    """身份一行：panzhaoguang（潘昭光）。显示名只从 config.json 取，不参与判定。"""
    prof = cfglib.resolve_profile(getattr(args, "profile", None))
    disp = (cfglib._load_config_file().get("profiles", {}).get(prof, {}) or {}).get("display_name")
    return f"{prof}（{disp}）" if disp else prof


def _site_txt(args) -> str:
    """企业一行：中文名（slug）；没配中文名就只显示 slug。"""
    prof = cfglib.resolve_profile(getattr(args, "profile", None))
    slug = cfglib.site_slug_of(prof)
    name = cfglib.site_name(prof)
    if not slug:
        return "未配置"
    return f"{name}（{slug}）" if name else slug


def cmd_profile(args) -> int:
    """企业自定义信息：show / refresh / path（数据就在 cache 目录，不另存副本）。"""
    sub = getattr(args, "profile_cmd", None) or "show"
    if sub == "path":
        emit(args, {"cache_dir": str(profilelib._path())})
        return EXIT_OK
    if sub == "refresh":
        client, _cfg = make_client(args)
        t0 = time.time()
        snap = profilelib.refresh(client)
        audit_call(args, client, "GET", "profile(refresh)", t0=t0)
        rows = [[profilelib.LABELS.get(k, k), v] for k, v in (snap.get("counts") or {}).items()]
        emit(args, snap, {"counts": snap.get("counts")},
             md=output.md_table(["类别", "条数"], rows, "企业自定义信息（已刷新）") if args.md else None)
        return EXIT_OK
    client = None
    try:
        client, _cfg = make_client(args)
    except Exception:
        pass
    st = profilelib.status(client)
    if not st.get("configured"):
        emit(args, st, {"warnings": [st.get("hint") or "缓存不全"]})
        return EXIT_OK
    if getattr(args, "full", False):
        data = profilelib.read(client)
        rows = [[p["label"], p["count"], f"{p['age_days']} 天" if p["age_days"] is not None else "-"]
                for p in data["parts"].values()]
        emit(args, data, {"oldest_days": st["oldest_days"], "stale": st["stale"]},
             md=output.md_table(["类别", "条数", "年龄"], rows, "企业自定义信息（全量）")
             if args.md else None)
        return EXIT_OK
    counts_txt = "，".join(f"{profilelib.LABELS.get(k, k)} {v}" for k, v in (st.get("counts") or {}).items())
    req = "、".join(
        (f"{c['name']}({c['id']}: "
         + "/".join(f"{v['value']}={v['label']}" for v in c.get("possible_values") or []) + ")")
        if c.get("possible_values") else f"{c['name']}({c['id']})"
        for c in st["required_custom_fields"]) or "无"
    brief = {"path": st["path"], "counts": st["counts"],
             "oldest_days": st["oldest_days"], "agent_ttl_days": st["agent_ttl_days"],
             "command_ttl_min": st["command_ttl_min"], "stale": st["stale"],
             "required_custom_fields": st["required_custom_fields"],
             "hint": "全量明细用 --full；rmx 自己按 1 小时重取，Agent 直接 Read 可用 7 天"}
    emit(args, brief, {"stale": st["stale"]},
         md=output.md_table(["项", "值"],
                            [["身份", _ident_txt(args)],
                             ["企业", _site_txt(args)],
                             ["存储目录", brief["path"]],
                             ["各类条数", counts_txt],
                             ["最旧一份", f"{brief['oldest_days']} 天前（Agent 阈值 {brief['agent_ttl_days']} 天）"],
                             ["rmx 取数阈值", f"{brief['command_ttl_min']} 分钟"],
                             ["过期", "是" if brief["stale"] else "否"],
                             ["必填自定义字段", req]],
                            "企业自定义信息") if args.md else None)
    return EXIT_OK

def cmd_raw(args) -> int:
    client, cfg = make_client(args)
    method = args.method.upper()
    path = args.path
    if not path.startswith("/"):
        path = "/" + path
    params = {}
    for kv in args.param or []:
        k, _, v = kv.partition("=")
        params[k] = v
    body = None
    if args.body_stdin:
        raw = sys.stdin.read()
        if raw.strip():
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                raise RedmineError("BAD_BODY", "--body-stdin 内容不是合法 JSON",
                                   exit_code=EXIT_USAGE)
    # 写方法同样过确认门禁（删除类操作只有这条路）
    if method in ("POST", "PUT", "DELETE"):
        if args.dry_run:
            emit(args, {"dry_run": True, "method": method, "path": path,
                        "params": params, "body": body})
            audit_call(args, client, method, path, params, ok=True, dry_run=True)
            return EXIT_OK
        confirm_or_exit(args, f"{method} {path}")
    t0 = time.time()
    data = client.request(method, path, params=params, body=body)
    audit_call(args, client, method, path, params, t0=t0)
    data, guard = _guard_bytes(data, args.max_bytes)
    emit(args, data, guard)
    return EXIT_OK
def _guard_bytes(data, max_bytes: int):
    """防止 raw 把全量响应灌进上下文：列表按条截断，dict 超限直接报错。"""
    if not max_bytes or max_bytes <= 0:
        return data, None
    size = len(json.dumps(data, ensure_ascii=False)) if data is not None else 0
    if size <= max_bytes:
        return data, None
    if isinstance(data, list):
        kept = []
        used = 2
        for item in data:
            item_size = len(json.dumps(item, ensure_ascii=False)) + 1
            if used + item_size > max_bytes:
                break
            kept.append(item)
            used += item_size
        return kept, {"truncated": True, "total": len(data), "returned": len(kept),
                      "bytes": size, "max_bytes": max_bytes,
                      "hint": "用 --param limit/offset 分页，或 --max-bytes 调大"}
    if isinstance(data, dict):
        # 常见形状 {"issues": [...], "total_count": n}：截断里面那条列表，保留外壳
        lists = [k for k, v in data.items() if isinstance(v, list)]
        if len(lists) == 1:
            k = lists[0]
            kept, guard = _guard_bytes(data[k], max_bytes)
            merged = dict(data)
            merged[k] = kept
            return merged, dict(guard or {}, container=k, bytes=size, max_bytes=max_bytes)
    raise RedmineError(
        "RESPONSE_TOO_LARGE",
        f"响应 {size} 字节，超过 --max-bytes {max_bytes}；已中止以免污染上下文",
        hint="加 --param limit=… 缩小范围，或 --max-bytes 调大；也可以 --fields/--jq 取需要的字段",
        exit_code=EXIT_USAGE)
