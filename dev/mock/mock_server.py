#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地假 Redmine：覆盖测试矩阵。

路由行为：
  /users/current.json            200
  /users.json                    403（非管理员，测降级）
  /projects.json                 200（支持 offset/limit；也提供忽略分页模式）
  /issues.json                   200 分页（total 250）
  /issues/<id>.json              200（include=allowed_statuses 可用）
  /issues/<id>.json  PUT         204；PUT id=4999 时 422 校验错误样例
  /issues.json      POST         201；subject 为空 422
  /time_entries.json             200（hours 含 "8/1" / 0.25 / "1.5" 三种形态）
  /projects/1/memberships.json   200（测降级）
  /issue_statuses.json 等        200
  /admin/info.json               403（非管理员，测版本探测回退）
  /                              假 HTML，footer 含 Powered by Redmine 6.0.5

启动: python3 mock/mock_server.py [port]     默认 8989
计数文件（供测试断言）: mock/_mock_state.json
"""
from __future__ import annotations

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

STATE_FILE = Path(__file__).parent / "_mock_state.json"
_STATE_LOCK = threading.Lock()

STATUSES = [{"id": 1, "name": "New", "is_closed": False},
            {"id": 2, "name": "In Progress", "is_closed": False},
            {"id": 3, "name": "Resolved", "is_closed": False},
            {"id": 5, "name": "Closed", "is_closed": True},
            {"id": 6, "name": "Rejected", "is_closed": True}]
TRACKERS = [{"id": 1, "name": "Bug"}, {"id": 2, "name": "Feature"}, {"id": 3, "name": "需求"}]
PRIORITIES = [{"id": 3, "name": "Low"}, {"id": 4, "name": "Normal"}, {"id": 5, "name": "High"}]

TOTAL_ISSUES = 250


def make_issue(i: int) -> dict:
    status = STATUSES[i % len(STATUSES)]  # i%5==4 -> Closed
    return {
        "id": i,
        "project": {"id": 1, "name": "VPP DR 平台"},
        "tracker": TRACKERS[i % len(TRACKERS)],
        "status": status,
        "priority": PRIORITIES[i % len(PRIORITIES)],
        "author": {"id": 2, "name": "张三"},
        "assigned_to": ({"id": 10 + (i % 2), "name": f"成员{i % 2}号"} if i % 3 else None),
        "subject": f"测试问题 #{i}",
        "description": "mock 描述",
        "start_date": "2026-11-01",
        "due_date": "2026-12-01" if i % 3 else None,
        "done_ratio": (i * 7) % 101,
        "estimated_hours": (i % 8) or None,
        "created_on": "2026-11-01T08:00:00Z",
        "updated_on": "2026-11-10T09:00:00Z",
        "parent": {"id": i - 1} if i in (101, 102, 103) else None,
        "custom_fields": [],
    }


def make_time_entries() -> list[dict]:
    """hours 三种形态: "8/1"（6.0.0/6.0.1 Rational）、0.25（float）、"1.5"（str float）。"""
    return [
        {"id": 1, "project": {"id": 1, "name": "VPP DR 平台"}, "issue": {"id": 1},
         "user": {"id": 10, "name": "成员0号"}, "activity": {"id": 9, "name": "开发"},
         "hours": "8/1", "comments": "", "spent_on": "2026-11-10"},
        {"id": 2, "project": {"id": 1, "name": "VPP DR 平台"}, "issue": {"id": 2},
         "user": {"id": 11, "name": "成员1号"}, "activity": {"id": 9, "name": "开发"},
         "hours": 0.25, "comments": "线上排查", "spent_on": "2026-11-10"},
        {"id": 3, "project": {"id": 2, "name": "多市场交易申报"}, "issue": {"id": 3},
         "user": {"id": 10, "name": "成员0号"}, "activity": {"id": 10, "name": "设计"},
         "hours": "1.5", "comments": "", "spent_on": "2026-11-11"},
        {"id": 4, "project": {"id": 1, "name": "VPP DR 平台"}, "issue": {"id": 1},
         "user": {"id": 11, "name": "成员1号"}, "activity": {"id": 9, "name": "开发"},
         "hours": "4/2", "comments": "", "spent_on": "2026-11-11"},
    ]


MEMBERSHIPS = [
    {"id": 1, "project": {"id": 1, "name": "VPP DR 平台"},
     "user": {"id": 10, "name": "成员0号"}, "roles": [{"id": 4, "name": "Developer"}]},
    {"id": 2, "project": {"id": 1, "name": "VPP DR 平台"},
     "user": {"id": 11, "name": "成员1号"},
     "roles": [{"id": 3, "name": "Manager"}, {"id": 4, "name": "Developer"}]},
    {"id": 3, "project": {"id": 1, "name": "VPP DR 平台"},
     "group": {"id": 20, "name": "前端组"},
     "roles": [{"id": 4, "name": "Developer", "inherited": True}]},
]

GROUPS = [
    {"id": 1, "name": "创新部",
     "users": [{"id": 10, "name": "成员0号"}, {"id": 11, "name": "成员1号"}]},
]

QUERIES = [
    {"id": 1, "name": "A1-我被指派的问题", "is_public": True, "project_id": None},
    {"id": 2, "name": "A2-我报告的问题", "is_public": True, "project_id": None},
    {"id": 3, "name": "T2-下周到期问题", "is_public": True, "project_id": None},
]

PROJECTS = [
    {"id": 1, "identifier": "vpp-dr", "name": "VPP DR 平台", "is_public": False,
     "created_on": "2026-01-01T00:00:00Z", "status": 1,
     "trackers": TRACKERS, "enabled_modules": ["issue_tracking", "time_tracking"]},
    {"id": 2, "identifier": "multi-market", "name": "多市场交易申报", "is_public": False,
     "created_on": "2026-03-01T00:00:00Z", "status": 1,
     "trackers": TRACKERS, "enabled_modules": ["issue_tracking"]},
]

VERSIONS = [
    {"id": 1, "project": {"id": 1, "name": "VPP DR 平台"}, "name": "v1.0.0",
     "status": "open", "sharing": "none", "due_date": "2026-12-15",
     "estimated_hours": "120/1", "spent_hours": "45/1", "description": "MVP 版本"},
    {"id": 2, "project": {"id": 1, "name": "VPP DR 平台"}, "name": "v1.1.0",
     "status": "locked", "sharing": "none", "due_date": "2027-02-01",
     "estimated_hours": None, "spent_hours": None, "description": ""},
]


def bump_state(key: str) -> int:
    with _STATE_LOCK:
        try:
            state = json.loads(STATE_FILE.read_text())
        except Exception:
            state = {}
        state[key] = state.get(key, 0) + 1
        STATE_FILE.write_text(json.dumps(state))
        return state[key]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 静默
        pass

    # ------------------------------------------------------------ helpers

    def _send(self, status: int, body: dict | list | str):
        if isinstance(body, (dict, list)):
            payload = json.dumps(body, ensure_ascii=False).encode()
            ctype = "application/json; charset=utf-8"
        else:
            payload = body.encode()
            ctype = "text/html; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Date", self.date_time_string())
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_bytes(self, status: int, payload: bytes, ctype: str):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Date", self.date_time_string())
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode())
        except Exception:
            return {}

    # ------------------------------------------------------------ handlers

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        limit = int(q.get("limit", 25))
        offset = int(q.get("offset", 0))

        if path == "/" or path == "":
            self._send(200, "<html><body><div id='footer'>"
                            "Powered by <a href='https://www.redmine.org/'>Redmine</a> 6.0.5"
                            "</div></body></html>")
        elif path == "/admin/info.json":
            self._send(403, {"errors": ["Administrator permission required"]})
        elif path == "/users/current.json":
            self._send(200, {"user": {
                "id": 10, "login": "panzh", "firstname": "盘", "lastname": "ZH",
                "admin": False, "api_key": "0123456789abcdef0123456789abcdef01234567",
                "created_on": "2026-01-01T00:00:00Z",
                "memberships": [{"id": 1, "project": {"id": 1, "name": "VPP DR 平台"},
                                 "roles": [{"id": 4, "name": "Developer"}]}]}})
        elif path == "/users.json":
            self._send(403, {"errors": ["Administrator permission required"]})
        elif path == "/projects.json":
            bump_state("get_projects")
            # 完全兼容模式：尊重 offset/limit
            batch = PROJECTS[offset:offset + limit]
            self._send(200, {"projects": batch, "total_count": len(PROJECTS),
                             "offset": offset, "limit": limit})
        elif path == "/groups.json":
            self._send(200, {"groups": [{"id": g["id"], "name": g["name"]} for g in GROUPS],
                             "total_count": len(GROUPS)})
        elif re.fullmatch(r"/groups/\d+\.json", path):
            gid = int(path.split("/")[2].split(".")[0])
            g = next((x for x in GROUPS if x["id"] == gid), None)
            if not g:
                self._send(404, {"errors": ["Group not found"]})
            elif q.get("include") == "users":
                self._send(200, {"group": {"id": g["id"], "name": g["name"],
                                           "users": g["users"]}})
            else:
                self._send(200, {"group": {"id": g["id"], "name": g["name"]}})
        elif path == "/_state":
            try:
                self._send(200, json.loads(STATE_FILE.read_text()))
            except Exception:
                self._send(200, {})
        elif path == "/queries.json":
            bump_state("get_queries")
            self._send(200, {"queries": QUERIES, "total_count": len(QUERIES)})
        elif path == "/issues.json":
            all_items = [make_issue(i) for i in range(1, TOTAL_ISSUES + 1)]
            # 模拟 status_id 过滤语义：默认只返回 open（mock 简化：全返回但 total 按过滤）
            status_filter = q.get("status_id", "open")
            if status_filter == "open":
                all_items = [x for x in all_items if x["status"]["id"] in (1, 2, 3)]
            elif status_filter == "closed":
                all_items = [x for x in all_items if x["status"]["is_closed"]]
            if q.get("query_id") == "1":
                all_items = [x for x in all_items
                             if x["assigned_to"] and x["assigned_to"]["id"] == 10]
            # assigned_to_id 过滤
            if q.get("assigned_to_id"):
                if q["assigned_to_id"] == "me":
                    all_items = [x for x in all_items if x["assigned_to"] and x["assigned_to"]["id"] == 10]
                else:
                    try:
                        uid = int(q["assigned_to_id"])
                        all_items = [x for x in all_items if x["assigned_to"] and x["assigned_to"]["id"] == uid]
                    except ValueError:
                        pass
            if q.get("project_id"):
                all_items = [x for x in all_items if x["project"]["id"] == int(q["project_id"])]
            if q.get("updated_on", "").startswith(">="):
                all_items = [x for x in all_items]  # mock 不实现时间过滤，返回全集
            batch = all_items[offset:offset + limit]
            self._send(200, {"issues": batch, "total_count": len(all_items),
                             "offset": offset, "limit": limit})
        elif re.fullmatch(r"/issues/\d+\.json", path):
            iid = int(re.match(r"/issues/(\d+)\.json", path).group(1))
            include = q.get("include", "")
            issue = make_issue(iid if iid < TOTAL_ISSUES else 1)
            issue["id"] = iid
            if "allowed_statuses" in include:
                issue["allowed_statuses"] = [STATUSES[1], STATUSES[2], STATUSES[3]]
            if "journals" in include:
                issue["journals"] = [{
                    "id": 1, "user": {"id": 2, "name": "张三"}, "notes": "备注示例",
                    "created_on": "2026-11-02T10:00:00Z", "updated_on": "2026-11-02T10:00:00Z",
                    "updated_by": {"id": 2, "name": "张三"}, "details": []}]
            if "children" in include:
                issue["children"] = [make_issue(c) for c in (101, 102, 103)] if iid == 100 else []
            self._send(200, {"issue": issue})
        elif path == "/time_entries.json":
            entries = make_time_entries()
            uid = q.get("user_id")
            if uid == "me":
                uid = "10"
            if uid:
                entries = [e for e in entries if str(e["user"]["id"]) == str(uid)]
            total = len(entries)
            entries = entries[offset:offset + limit]
            self._send(200, {"time_entries": entries, "total_count": total,
                             "offset": offset, "limit": limit})
        elif path == "/projects/1/memberships.json":
            bump_state("get_memberships")
            self._send(200, {"memberships": MEMBERSHIPS, "total_count": len(MEMBERSHIPS),
                             "offset": 0, "limit": limit})
        elif path == "/projects/1/versions.json":
            self._send(200, {"versions": VERSIONS, "total_count": len(VERSIONS)})
        elif path == "/attachments/1.json":
            self._send(200, {"attachment": {
                "id": 1, "filename": "note.txt", "filesize": 13,
                "content_type": "text/plain", "author": {"id": 10, "name": "成员0号"},
                "created_on": "2026-11-20T10:00:00Z", "description": "示例附件",
                "content_url": f"http://127.0.0.1:{self.server.server_address[1]}"
                               "/attachments/download/1/note.txt"}})
        elif path == "/attachments/download/1/note.txt":
            self._send_bytes(200, b"hello redmine", "text/plain")
        elif path == "/search.json":
            q = q or {}
            self._send(200, {"results": [
                {"id": 1, "title": "测试问题 #1", "type": "issue", "url": "/issues/1",
                 "description": "mock 命中", "datetime": "2026-11-10T09:00:00Z"},
                {"id": 2, "title": "Wiki Home", "type": "wiki-page",
                 "url": "/projects/1/wiki/Home", "description": "", "datetime": None}],
                "total_count": 2, "offset": 0, "limit": 25})
        elif re.fullmatch(r"/projects/\d+/wiki/index\.json", path):
            self._send(200, {"wiki_pages": [
                {"title": "Home", "version": 3, "parent": None,
                 "updated_on": "2026-11-01T10:00:00Z"},
                {"title": "子页面 一", "version": 1, "parent": {"title": "Home"},
                 "updated_on": "2026-11-02T10:00:00Z"}]})
        elif re.fullmatch(r"/projects/\d+/wiki/.+\.json", path):
            title = re.match(r"/projects/\d+/wiki/(.+)\.json", path).group(1)
            if title == "Missing":
                self._send(404, {"errors": ["Page not found"]})
                return
            self._send(200, {"wiki_page": {
                "title": title, "version": 2, "parent": None,
                "author": {"id": 10, "name": "成员0号"},
                "updated_on": "2026-11-01T10:00:00Z", "text": "# 标题\n\n正文"}})
        elif path == "/issue_statuses.json":
            self._send(200, {"issue_statuses": STATUSES})
        elif path == "/trackers.json":
            self._send(200, {"trackers": TRACKERS})
        elif path == "/enumerations/issue_priorities.json":
            self._send(200, {"issue_priorities": PRIORITIES})
        elif path == "/enumerations/time_entry_activities.json":
            self._send(200, {"time_entry_activities": [
                {"id": 9, "name": "开发", "default": True},
                {"id": 10, "name": "设计", "default": False}]})
        elif path == "/custom_fields.json":
            self._send(200, {"custom_fields": [
                {"id": 2, "name": "来源", "field_format": "enumeration", "is_required": True,
                 "default_value": "17", "possible_values": [{"value": "17", "label": "内部"},
                                                            {"value": "16", "label": "外部"}],
                 "trackers": [{"id": 2, "name": "Feature"}]},
                {"id": 30, "name": "评分", "field_format": "list", "is_required": False,
                 "possible_values": [{"value": "A", "label": "A"}, {"value": "B", "label": "B"}]},
            ]})
        elif path == "/roles.json":
            self._send(403, {"errors": ["Administrator permission required"]})
        else:
            m = re.fullmatch(r"/time_entries/(\d+)\.json", path)
            if m:
                tid = int(m.group(1))
                found = next((e for e in make_time_entries() if e["id"] == tid), None)
                if found:
                    self._send(200, {"time_entry": found})
                else:
                    self._send(404, {"errors": ["Time entry not found"]})
                return
            m = re.fullmatch(r"/projects/(\d+)\.json", path)
            if m:
                pid = int(m.group(1))
                found = next((p for p in PROJECTS if p["id"] == pid), None)
                if found:
                    self._send(200, {"project": found})
                else:
                    self._send(404, {"errors": ["Project not found"]})
                return
            self._send(404, {"errors": [f"{path} not found"]})

    def do_POST(self):
        parts = urlsplit(self.path)
        body = self._json_body()
        if parts.path == "/issues.json":
            issue = body.get("issue", {})
            if not issue.get("subject"):
                self._send(422, {"errors": ["Subject cannot be blank"]})
                return
            n = bump_state("issues_created")
            new_issue = make_issue(1)
            new_issue["id"] = 9000 + n
            new_issue["subject"] = issue.get("subject")
            new_issue["parent"] = ({"id": issue["parent_issue_id"]}
                                   if issue.get("parent_issue_id") else None)
            self._send(201, {"issue": new_issue})
        elif parts.path == "/uploads.json":
            raw = body or {}
            self._send(201, {"upload": {"token": "tok-1",
                                        "filename": raw.get("filename") or "file.bin"}})
        elif re.fullmatch(r"/projects/\d+/wiki\.json", parts.path):
            self._send(201, {"wiki_page": {"title": (body.get("wiki_page") or {}).get("title", "New"),
                                           "version": 1}})
        elif parts.path == "/time_entries.json":
            te = body.get("time_entry", {})
            if not te.get("hours"):
                self._send(422, {"errors": ["Hours cannot be blank"]})
                return
            n = bump_state("time_entries_created")
            self._send(201, {"time_entry": {
                "id": 7000 + n, "hours": te["hours"],
                "spent_on": te.get("spent_on") or "2026-12-09",
                "comments": te.get("comments"), "activity": {"id": 9, "name": "开发"},
                "user": {"id": 10, "name": "盘 ZH"},
                "project": {"id": te.get("project_id") or 1, "name": "VPP DR 平台"},
                "issue": {"id": te["issue_id"]} if te.get("issue_id") else None}})
        else:
            self._send(404, {"errors": [f"{parts.path} not found"]})

    def do_PUT(self):
        parts = urlsplit(self.path)
        body = self._json_body()
        m = re.fullmatch(r"/issues/(\d+)\.json", parts.path)
        if m:
            iid = int(m.group(1))
            if iid == 4999:
                self._send(422, {"errors": ["Start date must be before due date", "Subject cannot be blank"]})
                return
            bump_state("issues_updated")
            self._send(204, "")
            return
        m = re.fullmatch(r"/time_entries/(\d+)\.json", parts.path)
        if m:
            tid = int(m.group(1))
            if tid not in {1, 2, 3, 4}:
                self._send(404, {"errors": ["Time entry not found"]})
                return
            te = body.get("time_entry", {})
            if "hours" in te and te["hours"] in ("abc", "", None):
                self._send(422, {"errors": ["Hours is invalid"]})
                return
            bump_state("time_entries_updated")
            self._send(204, "")
            return
        m = re.fullmatch(r"/projects/(\d+)/wiki/(.+)\.json", parts.path)
        if m:
            title = m.group(2)
            if title in ("Home", "子页面%20一"):
                self._send(204, "")
            else:
                self._send(404, {"errors": ["Page not found"]})
            return
        m = re.fullmatch(r"/projects/(\d+)\.json", parts.path)
        if m:
            pid = int(m.group(1))
            if pid not in {1, 2}:
                self._send(404, {"errors": ["Project not found"]})
                return
            proj = body.get("project", {})
            if "name" in proj and not proj["name"]:
                self._send(422, {"errors": ["Name cannot be blank"]})
                return
            for item in PROJECTS:
                if item["id"] == pid:
                    item.update({k: v for k, v in proj.items() if k != "id"})
            bump_state("projects_updated")
            self._send(204, "")
            return
        self._send(404, {"errors": [f"{parts.path} not found"]})


    def do_DELETE(self):
        parts = urlsplit(self.path)
        path = parts.path
        if (re.fullmatch(r"/issues/\d+\.json", path)
                or re.fullmatch(r"/time_entries/\d+\.json", path)
                or re.fullmatch(r"/attachments/\d+\.json", path)
                or re.fullmatch(r"/projects/\d+/wiki/.+\.json", path)):
            self._send(204, "")
            return
        self._send(404, {"errors": [f"{path} not found"]})


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8989
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"mock Redmine listening on http://127.0.0.1:{port}", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
