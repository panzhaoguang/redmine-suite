# -*- coding: utf-8 -*-
"""名称 → id 解析。

Redmine 的 REST 接口只认数字 id，但人（和 Agent）记的是「任务 / 已解决 / 开发 / 张三」。
这里统一把名称换成 id：数字原样通过，名称做精确 → 忽略大小写 → 唯一子串三级匹配，
多个候选项直接报错并列出候选，绝不猜。

磁盘缓存 + 两个阈值（同一个文件，不是两套数据）：
  rmx 自己取数：1 小时。命令要「现在」的数据，1h 内命中即可挡掉大量重复请求。
  Agent 直接 Read：7 天。人看/模型读的是「这台服务器长什么样」，7 天内足够稳。

所以文件一直在 `~/.redmine-suite/cache/` 里，rmx 过期就重取，Agent 不必跟着 1h 节奏刷。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .errors import EXIT_USAGE, RedmineError

# kind -> (端点, 响应键)
KINDS = {
    "tracker": ("/trackers.json", "trackers"),
    "status": ("/issue_statuses.json", "issue_statuses"),
    "priority": ("/enumerations/issue_priorities.json", "issue_priorities"),
    "activity": ("/enumerations/time_entry_activities.json", "time_entry_activities"),
    "custom_field": ("/custom_fields.json", "custom_fields"),
}

_MEM: dict[str, tuple[float, list]] = {}

# 缓存文件结构版本：字段变化时 +1，旧文件自动失效，避免读到旧 schema 静默出错
SCHEMA = 2

# 两个阈值，对所有类型一致（不按数据类型分档）：
#   TTL       —— rmx 命令自己取数的门槛：1 小时，过期就重取
#   AGENT_TTL —— Agent 直接 Read 缓存文件可以接受到多旧：7 天
TTLS = {k: 3600 for k in ("tracker", "status", "priority", "activity", "custom_field",
                          "query", "project", "projectlist", "group", "user",
                          "members", "people", "proj")}
TTL = 3600
AGENT_TTL_DAYS_DEFAULT = 7
AGENT_TTL = AGENT_TTL_DAYS_DEFAULT * 24 * 3600   # 兼容旧引用（默认值）


def agent_ttl_days() -> float:
    """Agent 侧可接受的天数：config.json 里 profile.agent_cache_days，默认 7。

    这个值只影响「提醒/展示」，不影响 rmx 自己取数（rmx 固定 1 小时）。
    Agent 看到 cache status 里的年龄和这个阈值，自行决定要不要让用户刷新。
    """
    days = AGENT_TTL_DAYS_DEFAULT
    try:
        raw = json.loads((_home() / "config.json").read_text(encoding="utf-8"))
        prof = (raw.get("profiles") or {}).get(os.environ.get("REDMINE_PROFILE") or "default") or {}
        v = prof.get("agent_cache_days")
        if v not in (None, ""):
            days = float(v)
    except (OSError, ValueError, TypeError):
        pass
    return days


def agent_ttl() -> int:
    return int(agent_ttl_days() * 86400)

# agent 可以直接 Read 的缓存清单：kind -> 说明
CACHE_KINDS = {
    "projectlist": "项目列表（按参数组合缓存，agent 可直接读）",
    "project": "项目（id/identifier/name/status/parent）",
    "query": "已存查询（id/name/is_public/project_id）",
    "group": "群组/部门（id/name）",
    "user": "用户（id/name/login）",
    "members": "项目成员（id/name/login/角色，按项目分文件）",
    "people": "见过的人（指派/作者/评论人，按项目分文件，供按名字指派）",
    "proj": "项目配置包（基础信息/跟踪器/模块/分类/成员/版本，按项目分文件）",
    "status": "状态枚举",
    "tracker": "跟踪器枚举",
    "priority": "优先级枚举",
    "activity": "工时活动枚举",
    "custom_field": "自定义字段（id/名称/是否必填/可选值）",
}
TTL = 3600          # 兼容旧引用
_FORCE = False      # 全局 --refresh


def set_refresh(flag: bool) -> None:
    global _FORCE
    _FORCE = bool(flag)


def _ttl(kind: str) -> int:
    return TTLS.get(kind, TTL)


def _home() -> Path:
    return Path(os.environ.get("REDMINE_SUITE_HOME") or (Path.home() / ".redmine-suite"))


# 企业级（同一 Redmine 上的所有人看到的一样）；其余都按账号隔离
SITE_KINDS = ("status", "tracker", "priority", "activity", "custom_field")


def _cache_dir_for(client, kind: str | None = None) -> Path:
    """缓存目录：企业级枚举放 <home>/sites/<企业>/cache/，账号相关放该用户的 cache/。

    角色/已存查询/项目/成员是「按账号可见性」返回的，混放会让 A 的缓存被 B 读到；
    状态/跟踪器/优先级/活动/自定义字段是实例配置，所有用户相同，没必要各存一份。
    """
    from . import config as cfglib
    profile = getattr(client, "profile", None) or cfglib.resolve_profile()
    if kind in SITE_KINDS:
        d = cfglib.profile_site(profile) / cfglib.CACHE_DIR
    else:
        d = cfglib.profile_dir(profile) / cfglib.CACHE_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cache_file(client, kind: str) -> Path:
    slug = (getattr(client, "base_url", "") or "").replace("/", "_").replace(":", "_")
    return _cache_dir_for(client, kind) / f"cache-{slug}-{kind}.json"


def _load_cached(client, kind: str) -> list | None:
    path = _cache_file(client, kind)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("v") != SCHEMA:
            return None
        if time.time() - raw.get("ts", 0) > _ttl(kind):
            return None
        return raw.get("items")
    except (OSError, ValueError):
        return None


def _store_cached(client, kind: str, items: list) -> None:
    try:
        path = _cache_file(client, kind)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"v": SCHEMA, "ts": int(time.time()), "items": items},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)   # 原子替换，避免并发写出半截 JSON
    except OSError:
        pass


def invalidate(client, kind: str) -> None:
    """写操作后主动失效（如改了项目名）。"""
    _MEM.pop(f"{getattr(client, 'base_url', '')}|{kind}", None)
    try:
        _cache_file(client, kind).unlink()
    except OSError:
        pass


def _cached(client, kind: str, fetch, refresh: bool = False) -> list:
    """内存 → 磁盘 → 抓取；--refresh 强制跳过前两层。"""
    refresh = refresh or _FORCE
    ck = f"{getattr(client, 'base_url', '')}|{kind}"
    if not refresh:
        hit = _MEM.get(ck)
        if hit and time.time() - hit[0] <= _ttl(kind):
            return hit[1]
        cached = _load_cached(client, kind)
        if cached is not None:
            _MEM[ck] = (time.time(), cached)
            return cached
    items = fetch() or []
    _MEM[ck] = (time.time(), items)
    _store_cached(client, kind, items)
    return items


def enum_items(client, kind: str, refresh: bool = False) -> list:
    """取枚举列表（内存 → 磁盘 → HTTP）。"""
    path, key = KINDS[kind]

    def fetch():
        data = client.get(path) or {}
        return data.get(key, []) or []

    return _cached(client, kind, fetch, refresh)


def _pick(kind: str, value: str, items: list, field: str = "id"):
    low = value.strip().lower()
    exact = [i for i in items if str(i.get("name", "")) == value]
    ci = [i for i in items if str(i.get("name", "")).lower() == low]
    sub = [i for i in items if low in str(i.get("name", "")).lower()]
    for group in (exact, ci, sub):
        if len(group) == 1:
            return group[0].get(field)
        if len(group) > 1:
            names = [i.get("name") for i in group]
            raise RedmineError(
                "AMBIGUOUS_NAME", f"{kind}「{value}」有多个匹配: {names}",
                hint=f"用 id 或写全名称。可选: {[i.get('name') for i in items]}",
                exit_code=EXIT_USAGE)
    names = [i.get("name") for i in items if i.get("name")]
    preview = names[:20] + ([f"…另 {len(names) - 20} 个"] if len(names) > 20 else [])
    gap = " " if kind.isascii() else ""
    raise RedmineError(
        "UNKNOWN_NAME", f"找不到{gap}{kind}「{value}」",
        hint=f"可选值: {preview}",
        exit_code=EXIT_USAGE)


def resolve_enum(client, kind: str, value):
    """把枚举名称换成 id；数字原样返回。

    缓存过期前管理员新加了枚举项时，第一次会 UNKNOWN_NAME —— 此时强制刷新一次再试，
    避免用户/AI 只因为缓存要等 1 小时而卡住。
    """
    if value in (None, ""):
        return None
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    try:
        return _pick(kind, s, enum_items(client, kind))
    except RedmineError as e:
        if e.code != "UNKNOWN_NAME":
            raise
        return _pick(kind, s, enum_items(client, kind, refresh=True))


def project_items(client, refresh: bool = False) -> list:
    """项目列表缓存：名称解析用，只留 id/identifier/name/status/parent。"""
    def fetch():
        projects, _meta = client.get_all("/projects.json")
        return [{"id": p.get("id"), "identifier": p.get("identifier"),
                 "name": p.get("name"), "status": p.get("status"),
                 "parent": p.get("parent")} for p in projects]
    return _cached(client, "project", fetch, refresh)


def resolve_project(client, value):
    """项目 id / identifier / 名称 → 数字 id（只想原样传的可不调用）。"""
    if value in (None, ""):
        return None
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    try:
        return _match_project(project_items(client), value, s)
    except RedmineError as e:
        if e.code != "UNKNOWN_NAME":
            raise
        # 缓存里没有：可能是新建项目，强制刷新一次再试（不必等 24h 过期）
        return _match_project(project_items(client, refresh=True), value, s)


def _match_project(projects, value, s):
    hits = [p for p in projects if p.get("name") == s or p.get("identifier") == s]
    if not hits:
        hits = [p for p in projects if s.lower() in str(p.get("name", "")).lower()]
    if len(hits) == 1:
        return hits[0].get("id")
    if not hits:
        raise RedmineError("UNKNOWN_NAME", f"找不到项目「{value}」",
                           hint="用 rmx project list 查看可用项目", exit_code=EXIT_USAGE)
    raise RedmineError("AMBIGUOUS_NAME",
                       f"项目「{value}」有多个匹配: {[h.get('name') for h in hits]}",
                       exit_code=EXIT_USAGE)


def members_items(client, project_id, refresh: bool = False) -> list:
    """项目成员（含角色）：普通账号也能读 memberships，管理员不是必需。"""
    def fetch():
        rows, _meta = client.get_all(f"/projects/{project_id}/memberships.json")
        out = []
        for m in rows:
            u = m.get("user") or m.get("group") or {}
            roles = m.get("roles") or []
            out.append({"membership_id": m.get("id"),
                        "id": u.get("id"),
                        "name": u.get("name") or f"{u.get('lastname', '')}{u.get('firstname', '')}".strip(),
                        "login": u.get("login"),
                        "type": "group" if m.get("group") else "user",
                        "roles": [r.get("name") for r in roles],
                        "inherited": [r.get("name") for r in roles if r.get("inherited")]})
        return out
    return _cached(client, f"members-{project_id}", fetch, refresh)


def _people_file(client, project_id):
    return _cache_file(client, f"people-{project_id}")


def remember_people(client, issues, default_project=None) -> int:
    """把响应里「见过的人」增量并入 people-<项目id> 缓存。

    指派人、作者、评论人、关注人都算：普通账号读不到 /users.json，但只要在
    项目里出现过，就有 id/name 可用，指派时按名字解析不用再发请求。
    """
    groups: dict = {}
    for it in issues or []:
        if not isinstance(it, dict):
            continue
        pid = (it.get("project") or {}).get("id") or default_project
        if not pid:
            continue
        bucket = groups.setdefault(int(pid), {})
        people = [it.get("assigned_to"), it.get("author")]
        people += list(it.get("watchers") or [])
        people += [j.get("user") for j in (it.get("journals") or [])]
        for u in people:
            if not isinstance(u, dict) or not u.get("id"):
                continue
            uid = int(u["id"])
            name = (u.get("name")
                    or f"{u.get('lastname', '')}{u.get('firstname', '')}".strip())
            row = {"id": uid, "name": name, "login": u.get("login")}
            bucket[uid] = {k: v for k, v in row.items() if v}
    written = 0
    for pid, found in groups.items():
        if not found:
            continue
        path = _people_file(client, pid)
        items = []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("v") == SCHEMA:
                items = raw.get("items") or []
        except (OSError, ValueError):
            pass
        merged = {int(i["id"]): dict(i) for i in items if i.get("id") is not None}
        for uid, row in found.items():
            merged[uid] = {**merged.get(uid, {}), **row}
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"v": SCHEMA, "ts": int(time.time()),
                                       "items": sorted(merged.values(), key=lambda x: x["id"])},
                                      ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
            written += len(found)
        except OSError:
            pass
    return written


def people_items(client, project_id=None, refresh: bool = False) -> list:
    """people-<项目id> 缓存；不传项目时把该身份所有项目的人合并去重。"""
    if project_id:
        try:
            raw = json.loads(_people_file(client, project_id).read_text(encoding="utf-8"))
            return raw.get("items") or [] if raw.get("v") == SCHEMA else []
        except (OSError, ValueError):
            return []
    out: dict = {}
    try:
        for path in sorted(cache_dir(client).glob("cache-*-people-*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for it in raw.get("items") or []:
                if it.get("id") is not None:
                    out[int(it["id"])] = it
    except OSError:
        pass
    return list(out.values())


def known_people(client) -> list:
    """本地已知的人：所有 people-*/members-* 缓存合并去重（离线也能按名字指派）。"""
    out: dict = {}
    try:
        for pattern in ("cache-*-people-*.json", "cache-*-members-*.json"):
            for path in sorted(cache_dir(client).glob(pattern)):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                for it in raw.get("items") or []:
                    if it.get("id") is not None and int(it["id"]) not in out:
                        out[int(it["id"])] = {"id": int(it["id"]), "name": it.get("name"),
                                              "login": it.get("login")}
    except OSError:
        pass
    return list(out.values())


def project_bundle(client, project_id, refresh: bool = False) -> dict:
    """单个项目的「不常变」配置包：基础信息 + 跟踪器 + 模块 + 分类 + 成员 + 版本。

    一次抓齐存本地 1h：项目设置类数据几乎不动，反复查 members/versions 没必要重复请求。
    """
    def fetch():
        data = client.get(f"/projects/{project_id}.json",
                          {"include": "trackers,issue_categories,enabled_modules"}) or {}
        p = data.get("project", {}) or {}
        versions, _meta = client.get_all(f"/projects/{project_id}/versions.json",
                                         {"status": "*"})
        return [{
            "id": p.get("id"), "identifier": p.get("identifier"), "name": p.get("name"),
            "status": p.get("status"), "is_public": p.get("is_public"),
            "parent": p.get("parent"),
            "description": (p.get("description") or "")[:500],
            "created_on": p.get("created_on"), "updated_on": p.get("updated_on"),
            "trackers": [{"id": t.get("id"), "name": t.get("name")}
                         for t in (p.get("trackers") or [])],
            "modules": p.get("enabled_modules") or [],
            "categories": [{"id": c.get("id"), "name": c.get("name")}
                           for c in (p.get("issue_categories") or [])],
            "members": members_items(client, project_id),
            "versions": [{"id": v.get("id"), "name": v.get("name"),
                          "status": v.get("status"), "due_date": v.get("due_date")}
                         for v in versions],
        }]
    return _cached(client, f"proj-{project_id}", fetch, refresh)[0]


def user_items(client, refresh: bool = False) -> list:
    """用户名单缓存（需管理员；普通账号会 403，sync 会如实报错）。"""
    def fetch():
        users, _meta = client.get_all("/users.json", {"status": "*"})
        return [{"id": u.get("id"),
                 "name": f"{u.get('lastname', '')}{u.get('firstname', '')}".strip(),
                 "login": u.get("login")} for u in users]
    return _cached(client, "user", fetch, refresh)


def resolve_user(client, value, project_id=None):
    """用户 id / login / 姓名 / me → id。

    普通账号读不到 /users.json，所以先查项目成员（memberships），管理员再兜底 /users.json。
    """
    if value in (None, ""):
        return None
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    if s.lower() in ("me", "我"):
        me = client.whoami() or {}
        if not me.get("id"):
            raise RedmineError("UNKNOWN_NAME", "无法从 current.json 取到自己的 id",
                               exit_code=EXIT_USAGE)
        return me["id"]

    candidates: list[dict] = []
    if project_id:
        try:
            candidates = members_items(client, project_id)
        except RedmineError:
            pass
    # 项目成员拿不到（或已不是成员）时，用「响应里见过的人」兜底
    try:
        known = {int(c["id"]): c for c in candidates if c.get("id") is not None}
        for p in people_items(client, project_id):
            if p.get("id") is not None and int(p["id"]) not in known:
                candidates.append(p)
    except RedmineError:
        pass
    if not candidates:
        try:
            candidates = user_items(client)
        except RedmineError:
            pass
    if not candidates:
        candidates = people_items(client, None) or known_people(client)
    if not candidates:
        try:
            data = client.get("/users.json", {"name": s, "status": "*", "limit": 100}) or {}
            for u in data.get("users", []):
                candidates.append({"id": u.get("id"),
                                   "name": f"{u.get('lastname', '')}{u.get('firstname', '')}".strip(),
                                   "login": u.get("login")})
        except RedmineError:
            pass
    if not candidates:
        raise RedmineError(
            "UNKNOWN_NAME", f"找不到用户「{value}」",
            hint="普通账号只能解析项目成员；用 rmx project members <项目> 查看可指派的人",
            exit_code=EXIT_USAGE)
    return _pick("用户", s, candidates, field="id")


def resolve_version(client, project_id, value):
    """版本名称 → fixed_version_id；me/none 保持原样（Redmine 过滤器语义）。"""
    if value in (None, ""):
        return None
    s = str(value).strip()
    if s.isdigit() or s in ("me", "none"):
        return int(s) if s.isdigit() else s
    if not project_id:
        raise RedmineError("VERSION_NEEDS_PROJECT",
                           "按名称指定版本时需要 --project（或配置 default_project）",
                           exit_code=EXIT_USAGE)
    data = client.get(f"/projects/{project_id}/versions.json", {"status": "*"}) or {}
    versions = data.get("versions", []) or []
    return _pick("版本", s, versions)


def list_queries(client, project_id=None) -> list:
    """已存查询（自定义 filter）。项目级查询只有带 project_id 才返回。"""
    params = {"project_id": project_id} if project_id else None
    data = client.get("/queries.json", params) or {}
    return data.get("queries", []) or []


def query_items(client, project_id=None, refresh: bool = False) -> list:
    """已存查询缓存（全局查询 24h；项目级查询每次现取，因为与项目绑定）。"""
    if project_id:
        items = list_queries(client, project_id)
        seen = {i.get("id") for i in items}
        items += [q for q in list_queries(client) if q.get("id") not in seen]
        return items
    return _cached(client, "query", lambda: list_queries(client), refresh)


def resolve_query(client, value, project_id=None):
    """把已存查询的名称换成 id；数字原样返回。"""
    if value in (None, ""):
        return None
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    try:
        return _pick("查询", s, query_items(client, project_id))
    except RedmineError as e:
        if e.code != "UNKNOWN_NAME":
            raise
        return _pick("查询", s, query_items(client, project_id, refresh=True))


def group_items(client, refresh: bool = False) -> list:
    """群组列表缓存（部门通常就是群组）。"""
    def fetch():
        data = client.get("/groups.json") or {}
        return [{"id": g.get("id"), "name": g.get("name")}
                for g in (data.get("groups") or [])]
    return _cached(client, "group", fetch, refresh)


def resolve_group(client, value):
    """群组/部门名称 → id。"""
    if value in (None, ""):
        return None
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    try:
        return _pick("群组", s, group_items(client))
    except RedmineError as e:
        if e.code != "UNKNOWN_NAME":
            raise
        return _pick("群组", s, group_items(client, refresh=True))


def group_members(client, group_id) -> list:
    """群组成员（id/name）。"""
    data = client.get(f"/groups/{group_id}.json", {"include": "users"}) or {}
    users = ((data.get("group") or {}).get("users") or [])
    return [{"id": u.get("id"),
             "name": u.get("name") or f"{u.get('lastname', '')}{u.get('firstname', '')}"}
            for u in users]


def cache_dir(client=None) -> Path:
    """缓存目录：当前身份的 <home>/users/<profile>/cache/（文件名含 host）。"""
    if client is not None:
        return _cache_dir_for(client)
    return _cache_dir_for(object())


def cache_entries(client) -> list:
    """列出当前服务器的缓存文件及其新鲜度，供 `rmx cache status` 与 agent 直接读取。"""
    out = []
    now = time.time()
    for kind, desc in CACHE_KINDS.items():
        if kind in ("members", "proj"):
            continue        # 只有按项目分文件的形式，下面单独发现
        path = _cache_file(client, kind)
        item = {"kind": kind, "desc": desc, "path": str(path),
                "exists": path.exists(), "count": None, "age_s": None,
                "ttl_s": _ttl(kind), "agent_ttl_s": agent_ttl(),
                "stale": None, "agent_stale": None}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                item["count"] = len(raw.get("items") or [])
                item["age_s"] = int(now - raw.get("ts", 0))
                item["stale"] = item["age_s"] > _ttl(kind)
                item["agent_stale"] = item["age_s"] > agent_ttl()
            except (OSError, ValueError):
                item["stale"] = True
        out.append(item)
    # 项目成员缓存按项目分文件，动态发现
    slug = (getattr(client, "base_url", "") or "").replace("/", "_").replace(":", "_")
    for path in sorted(cache_dir(client).glob(f"cache-{slug}-proj-*.json")):
        pid = path.stem.rsplit("-", 1)[-1]
        item = {"kind": f"proj-{pid}", "desc": f"项目 {pid} 配置包",
                "path": str(path), "exists": True, "count": None, "age_s": None,
                "ttl_s": _ttl("proj"), "agent_ttl_s": agent_ttl(),
                "stale": None, "agent_stale": None}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            item["count"] = len(raw.get("items") or [])
            item["age_s"] = int(now - raw.get("ts", 0))
            item["stale"] = item["age_s"] > _ttl("proj")
            item["agent_stale"] = item["age_s"] > agent_ttl()
        except (OSError, ValueError):
            item["stale"] = True
        out.append(item)
    for kind_name, desc_txt in (("people", "项目 {pid} 见过的人"),
                                ("members", "项目 {pid} 成员")):
        for path in sorted(cache_dir(client).glob(f"cache-{slug}-{kind_name}-*.json")):
            pid = path.stem.rsplit("-", 1)[-1]
            item = {"kind": f"{kind_name}-{pid}", "desc": desc_txt.format(pid=pid),
                    "path": str(path), "exists": True, "count": None, "age_s": None,
                    "ttl_s": _ttl(kind_name), "agent_ttl_s": agent_ttl(),
                    "stale": None, "agent_stale": None}
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                item["count"] = len(raw.get("items") or [])
                item["age_s"] = int(now - raw.get("ts", 0))
                item["stale"] = item["age_s"] > _ttl(kind_name)
                item["agent_stale"] = item["age_s"] > agent_ttl()
            except (OSError, ValueError):
                item["stale"] = True
            out.append(item)
    return out


def sync_cache(client, only=None, if_stale: bool = False) -> list:
    """刷新缓存文件；only 限定 kind，if_stale 只刷已过期的（自动化用）。"""
    wanted = set(only or CACHE_KINDS)
    if if_stale:
        fresh = {e["kind"] for e in cache_entries(client)
                 if e.get("exists") and e.get("stale") is False}
        wanted -= fresh
    results = []
    kinds = list(CACHE_KINDS) + [k for k in wanted if k.startswith("members-")]
    for kind in kinds:
        if kind not in wanted:
            continue
        try:
            if kind in KINDS:
                items = enum_items(client, kind, refresh=True)
            elif kind == "project":
                items = project_items(client, refresh=True)
            elif kind == "query":
                items = query_items(client, refresh=True)
            elif kind == "group":
                items = group_items(client, refresh=True)
            elif kind == "user":
                items = user_items(client, refresh=True)
            elif kind.startswith("proj-"):
                items = [project_bundle(client, int(kind.split("-", 1)[1]), refresh=True)]
            elif kind.startswith("members-"):
                items = members_items(client, int(kind.split("-", 1)[1]), refresh=True)
            else:
                continue
            results.append({"kind": kind, "ok": True, "count": len(items),
                            "path": str(_cache_file(client, kind))})
        except RedmineError as e:
            results.append({"kind": kind, "ok": False, "error": e.code,
                            "message": e.message})
    return results
