# -*- coding: utf-8 -*-
"""工作流观测缓存：把「某个跟踪器的某个状态能去哪」记到本地。

Redmine 的完整工作流矩阵（角色 × 跟踪器 × 状态）**没有 REST 端点**：
  - GET /workflows.json → 403（该路由只给管理员网页端 session 用）
  - 能拿到的只有「单条 issue 的 allowed_statuses」，且随账号角色、跟踪器而变

所以这里不假装有全量配置，只做**观测式记录**：每次流转/查看时把服务端返回的
allowed_statuses 记下来，按 (tracker_id, 当前状态) 归档，形成本账号实际可走的路径。

文件：`<home>/users/<profile>/cache/wf-<host>.json`（按身份分开：可去状态本就随角色变）
  {"v":1,"ts":…,"edges":{"6|新建":{"tracker":{"id":6,"name":"任务"},
                                  "from":{"id":1,"name":"新建"},
                                  "to":[{"id":10,"name":"已排期"}],"seen":ts}}}

本文件由 AI 生成（2.15.0），需人工复核。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

SCHEMA = 1
TTL = 86400        # 观测超过 1 天就视为可能过期（工作流改了会漂）


_PROFILE: str | None = None


def set_profile(name: str | None) -> None:
    """由 CLI 在构造客户端时钉住当前身份，避免观测写进别人的目录。"""
    global _PROFILE
    _PROFILE = name


def profile_name() -> str:
    from lib import config as cfglib
    return _PROFILE or cfglib.resolve_profile()


def _slug(base_url: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (base_url or "redmine").lower()).strip("-")


def path_for(base_url: str) -> Path:
    from lib import config as cfglib
    profile = profile_name()
    d = cfglib.profile_dir(profile) / cfglib.CACHE_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d / f"wf-{_slug(base_url)}.json"


def _read(base_url: str) -> dict:
    p = path_for(base_url)
    if not p.is_file():
        return {"v": SCHEMA, "ts": 0, "edges": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if data.get("v") != SCHEMA:
            return {"v": SCHEMA, "ts": 0, "edges": {}}
        data.setdefault("edges", {})
        return data
    except (json.JSONDecodeError, OSError):
        return {"v": SCHEMA, "ts": 0, "edges": {}}


def record(client, issue: dict) -> bool:
    """从一条带 allowed_statuses 的 issue 里提取流转边并落盘。返回是否有更新。"""
    allowed = issue.get("allowed_statuses")
    if allowed is None:
        return False
    tracker = issue.get("tracker") or {}
    cur = issue.get("status") or {}
    if not tracker.get("id") or not cur.get("name"):
        return False
    data = _read(client.base_url)
    key = f"{tracker['id']}|{cur['name']}"
    node = data["edges"].get(key) or {}
    targets = sorted({(t.get("id"), t.get("name")) for t in allowed if t.get("id")})
    new_to = [{"id": i, "name": n} for i, n in targets]
    changed = new_to != node.get("to")
    data["edges"][key] = {
        "tracker": {"id": tracker["id"], "name": tracker.get("name")},
        "from": {"id": cur.get("id"), "name": cur["name"]},
        "to": new_to,
        "seen": int(time.time()),
    }
    if changed:
        data["ts"] = int(time.time())
        _write(client.base_url, data)
    return changed


def _write(base_url: str, data: dict) -> None:
    from lib import config as cfglib
    p = path_for(base_url)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def snapshot(client, tracker: str | None = None) -> dict:
    """返回观测到的流转图（可按跟踪器 id/名称过滤）。"""
    data = _read(client.base_url)
    edges = list(data["edges"].values())
    if tracker:
        t = str(tracker)
        edges = [e for e in edges
                 if t == str(e["tracker"]["id"]) or t.lower() in (e["tracker"].get("name") or "").lower()]
    now = int(time.time())
    for e in edges:
        e["stale"] = (now - int(e.get("seen") or 0)) > TTL
    edges.sort(key=lambda e: (e["tracker"]["id"], e["from"]["id"] or 0))
    return {"v": data["v"], "file": str(path_for(client.base_url)),
            "count": len(edges), "edges": edges,
            "note": "基于实际调用观测，非完整工作流配置；完整矩阵需管理员在网页端查看"}
