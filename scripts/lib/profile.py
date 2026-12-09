# -*- coding: utf-8 -*-
"""企业自定义信息视图：状态、跟踪器、优先级、活动、自定义字段、已存查询、角色。

**不单独存一份**——数据就在 `~/.redmine-suite/cache/cache-<host>-<kind>.json` 里，
本模块只是把这些缓存文件聚合成「这个实例长什么样」给人/Agent 看。

两个阈值（对所有类型一致，不按类型分档）：
  rmx 自己取数    1 小时（lib/resolve.TTL）：命令要当前数据，过期就重取
  Agent 直接 Read 7 天（lib/resolve.AGENT_TTL）：看的是实例配置，7 天内足够稳

本文件由 AI 生成（2.16.2），需人工复核。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

# 聚合哪些 kind（顺序即展示顺序）
PARTS = ["status", "tracker", "priority", "activity", "custom_field", "query", "role"]
LABELS = {"status": "状态", "tracker": "跟踪器", "priority": "优先级",
          "activity": "工时活动", "custom_field": "自定义字段",
          "query": "已存查询", "role": "角色"}


def _resolve():
    from lib import resolve as resolvelib
    return resolvelib


def _path() -> Path:
    return _resolve().cache_dir()


def _read_kind(client, kind: str):
    """读单个缓存文件 → (items, ts)。没有就 (None, 0)。"""
    r = _resolve()
    p = r._cache_file(client, kind)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, 0
    return raw.get("items"), raw.get("ts") or 0


def _glob_kind(kind: str, host: str | None = None):
    """不传 client 时（无网/早期体检）按文件名找最近的一份。"""
    r = _resolve()
    base = r.cache_dir()
    files = sorted(base.glob(f"cache-*-{kind}.json")) if base.is_dir() else []
    if host:
        slug = host.replace("/", "_").replace(":", "_")
        files = [f for f in files if f.name.startswith(f"cache-{slug}-")]
    best = (None, 0)
    for f in files:
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (raw.get("ts") or 0) > best[1]:
            best = (raw.get("items"), raw.get("ts") or 0)
    return best


def _field_row(f: dict) -> dict:
    """自定义字段统一成好读的形状（Redmine 原名是 is_required / field_format）。"""
    return {
        "id": f.get("id"), "name": f.get("name"),
        "type": f.get("field_format") or f.get("type"),
        "required": bool(f.get("is_required", f.get("required"))),
        "default": f.get("default_value"),
        "possible_values": [{"value": str(v.get("value")), "label": v.get("label")}
                            for v in (f.get("possible_values") or [])],
        "trackers": [t.get("name") for t in (f.get("trackers") or [])],
    }


def _fetch_kind(client, kind: str, force: bool = False):
    r = _resolve()
    if kind in r.KINDS:
        return r.enum_items(client, kind, refresh=force) or []
    if kind == "query":
        return r._cached(client, "query",
                         lambda: (client.get("/queries.json") or {}).get("queries", []),
                         refresh=force) or []
    if kind == "role":
        try:
            return r._cached(client, "role",
                             lambda: (client.get("/roles.json") or {}).get("roles", []),
                             refresh=force) or []
        except Exception:
            return []
    return []


def refresh(client) -> dict:
    """重抓聚合的各类信息（角色无权限就留空），返回摘要。"""
    counts = {}
    for kind in PARTS:
        try:
            counts[kind] = len(_fetch_kind(client, kind, force=True))
        except Exception:
            counts[kind] = 0
    st = status(client)
    st["counts"] = counts
    st["stale"] = False
    st["refreshed"] = True
    return st


def status(client=None, host: str | None = None) -> dict:
    """只看本地缓存：有没有、条数、最旧一份多久。不发请求。"""
    r = _resolve()
    counts, ages, missing = {}, [], []
    for kind in PARTS:
        if client is not None:
            items, ts = _read_kind(client, kind)
        else:
            items, ts = _glob_kind(kind, host)
        counts[kind] = len(items) if items is not None else None
        if ts:
            ages.append((time.time() - ts) / 86400.0)
        elif kind in ("status", "tracker", "priority", "activity"):
            missing.append(kind)
    oldest = round(max(ages), 1) if ages else None
    if client is not None:
        items, _ = _read_kind(client, "custom_field")
    else:
        items, _ = _glob_kind("custom_field", host)
    required = [{"id": f.get("id"), "name": f.get("name"),
                 "possible_values": [{"value": str(v.get("value")), "label": v.get("label")}
                                     for v in (f.get("possible_values") or [])]}
                for f in (items or []) if f.get("is_required", f.get("required"))]
    days = int(r.AGENT_TTL / 86400.0)
    return {
        "configured": not missing,
        "path": str(_path()),
        "counts": counts,
        "oldest_days": oldest,
        "agent_ttl_days": days,
        "command_ttl_min": int(r.TTL / 60),
        "stale": oldest is not None and oldest > days,
        "missing": missing,
        "host": host,
        "required_custom_fields": required,
        "hint": "缓存不全，执行 `rmx profile refresh`（或 `rmx rules init`）"
                if missing else None,
    }


def read(client=None, host: str | None = None) -> dict:
    """聚合全量明细（`profile show --full` 用）。"""
    out = {"parts": {}}
    for kind in PARTS:
        if client is not None:
            items, ts = _read_kind(client, kind)
        else:
            items, ts = _glob_kind(kind, host)
        rows = items or []
        if kind == "custom_field":
            rows = [_field_row(f) for f in rows]
        out["parts"][kind] = {"label": LABELS[kind], "count": len(rows),
                              "age_days": round((time.time() - ts) / 86400.0, 1) if ts else None,
                              "items": rows}
    return out


def ensure(client, force: bool = False) -> dict:
    """缓存缺项或超过 Agent 阈值时补一次，否则直接用。"""
    st = status(client)
    if force or st["missing"] or st["stale"]:
        return refresh(client)
    return st
