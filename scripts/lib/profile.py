# -*- coding: utf-8 -*-
"""企业自定义信息的本地快照：状态、跟踪器、优先级、活动、自定义字段、已存查询、角色。

为什么要存：
  这些东西是「本实例说了算」的，REST 都拿得到但每次都要请求；而且 Agent 判断
  「这个单子该填什么」时必须先看见它们（比如来源=2 是 required、评分只有 A/B/C）。
  一次存成 profile.json，之后直接 Read，省掉一串请求。

更新节奏：**7 天**。企业改枚举/加字段不频繁，7 天足够新；要立刻生效用
  `RMX profile refresh`。项目/人员名单变化快，仍按 1 小时（见 lib/resolve.py）。

本文件由 AI 生成（2.16.0），需人工复核。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

PROFILE_FILE = "profile.json"
TTL_DAYS = 7
SCHEMA = 1


def _path() -> Path:
    from lib import config as cfglib
    return cfglib.home_dir() / PROFILE_FILE


def _home():
    from lib import config as cfglib
    return cfglib.home_dir()


def read() -> dict | None:
    p = _path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if raw.get("v") != SCHEMA:
        return None
    return raw


def _get(client, path: str, key: str, optional: bool = False) -> list:
    try:
        data = client.get(path) or {}
    except Exception:
        if optional:
            return []
        raise
    return data.get(key) or []


def build(client) -> dict:
    """抓一遍企业自定义信息（roles 需要管理员，拿不到就空着）。"""
    statuses = _get(client, "/issue_statuses.json", "issue_statuses")
    trackers = _get(client, "/trackers.json", "trackers")
    priorities = _get(client, "/enumerations/issue_priorities.json", "issue_priorities")
    activities = _get(client, "/enumerations/time_entry_activities.json", "time_entry_activities")
    fields = _get(client, "/custom_fields.json", "custom_fields", optional=True)
    queries = _get(client, "/queries.json", "queries", optional=True)
    roles = _get(client, "/roles.json", "roles", optional=True)

    cf_rows = []
    for f in fields:
        # Redmine 的字段名是 is_required / field_format，且 possible_values 带中文 label
        cf_rows.append({
            "id": f.get("id"), "name": f.get("name"),
            "type": f.get("field_format") or f.get("type"),
            "required": bool(f.get("is_required", f.get("required"))),
            "default": f.get("default_value"),
            "possible_values": [{"value": str(v.get("value")), "label": v.get("label")}
                                for v in (f.get("possible_values") or [])],
            "trackers": [t.get("name") for t in (f.get("trackers") or [])],
        })
    return {
        "v": SCHEMA,
        "fetched_at": int(time.time()),
        "ttl_days": TTL_DAYS,
        "host": getattr(client, "base_url", ""),
        "statuses": [{"id": s.get("id"), "name": s.get("name"),
                      "is_closed": bool(s.get("is_closed"))} for s in statuses],
        "trackers": [{"id": t.get("id"), "name": t.get("name")} for t in trackers],
        "priorities": [{"id": p.get("id"), "name": p.get("name")} for p in priorities],
        "activities": [{"id": a.get("id"), "name": a.get("name"),
                        "is_default": bool(a.get("default"))} for a in activities],
        "custom_fields": cf_rows,
        "required_custom_fields": [c for c in cf_rows if c["required"]],
        "queries": [{"id": q.get("id"), "name": q.get("name"),
                     "is_public": q.get("is_public"), "project_id": q.get("project_id")}
                    for q in queries],
        "roles": [{"id": r.get("id"), "name": r.get("name")} for r in (roles or [])],
        "counts": {
            "statuses": len(statuses), "trackers": len(trackers),
            "priorities": len(priorities), "activities": len(activities),
            "custom_fields": len(cf_rows), "queries": len(queries), "roles": len(roles or []),
        },
    }


def save(data: dict) -> Path:
    from lib import config as cfglib
    cfglib.ensure_dirs()
    p = _path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return p


def refresh(client) -> dict:
    data = build(client)
    data["path"] = str(save(data))
    return data


def age_days(data: dict | None) -> float | None:
    if not data:
        return None
    return round((time.time() - int(data.get("fetched_at") or 0)) / 86400.0, 1)


def status() -> dict:
    """只看本地：有没有、多旧、过期没。不发请求。"""
    data = read()
    if data is None:
        return {"configured": False, "path": str(_path()), "ttl_days": TTL_DAYS,
                "hint": "未初始化，执行 `rmx profile refresh`（或 `rmx rules init`）"}
    age = age_days(data)
    return {"configured": True, "path": str(_path()), "ttl_days": TTL_DAYS,
            "fetched_at": data.get("fetched_at"), "age_days": age,
            "stale": age is not None and age > TTL_DAYS,
            "host": data.get("host"), "counts": data.get("counts"),
            "required_custom_fields": [
                {"id": c["id"], "name": c["name"],
                 "possible_values": c["possible_values"]}
                for c in data.get("required_custom_fields") or []]}


def ensure(client, force: bool = False) -> dict:
    """有且未过期就用本地，否则抓一次。返回快照（带 path/stale 字段）。"""
    data = None if force else read()
    if data is None or (age_days(data) or 0) > TTL_DAYS:
        data = refresh(client)
        data["refreshed"] = True
    data.setdefault("path", str(_path()))
    data["age_days"] = age_days(data)
    data["stale"] = False
    return data
