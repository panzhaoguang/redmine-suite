# -*- coding: utf-8 -*-
"""必填规则：本地预校验，避免把注定 422 的请求发出去。

为什么放在本地：
  Redmine 的必填是「服务器端配置」（自定义字段 required、工作流、甚至插件），
  不同公司不一样。Agent 拿到 422 只知道失败，不知道缺什么；在这里先判一次，
  就能直接说「改为已解决需要 评分(30) 与 审核人(25)」。

两层规则，合并后生效：
  企业层  `<home>/sites/<企业>/rules.json`  实例的硬约束（管理员/实施时写死；按企业分开）
  个人层  `<home>/users/<profile>/rules.personal.json`  你自己的习惯（可选，覆盖或追加企业层）
          （未迁移的旧文件 `<home>/rules.personal.json` 仍会作为回落读取）

合并口径：
  - `time_log` / `transitions.<状态>`：
      `require`        个人层的同名键**替换**企业层列表
      `extra_require`  个人层的项**追加**到企业层之后（去重保序）
  - `limits`：逐键覆盖（只在个人层写 `daily_hours` 就只改这一项）
  - `defaults`：逐键覆盖，供 CLI 缺省值使用（如默认活动）
  两层文件都不存在 = 不校验（脚本化场景照常工作）。

按跟踪器细分（可选）：`transitions.<状态>.trackers.<跟踪器名>` 命中时**替换**该状态的基础
  require（也可以只写 extra_require 做追加），键 `"*"` 表示所有跟踪器的兜底。
  例：缺陷不需要来源 →
    "已排期": {"require": [...来源...],
               "trackers": {"缺陷": {"require": ["assigned_to","start_date","due_date"]}}}
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

RULES_FILE = "rules.json"
PERSONAL_FILE = "rules.personal.json"

DEFAULT_RULES = {
    "version": 1,
    "note": "企业与实例相关：改这里即可，保存后下一次调用立即生效；删除本文件则关闭本地预校验",
    "time_log": {"require": ["issue", "activity", "comment"]},
    "transitions": {
        "已排期": {"require": ["assigned_to", "start_date", "due_date", "custom_field:2"],
                   "trackers": {}},
        "已解决": {"require": ["custom_field:30", "custom_field:25"], "trackers": {}},
    },
    "limits": {"daily_hours": 12},
    "labels": {
        "issue": "issue（问题）",
        "activity": "活动（activity，如 开发/测试）",
        "comment": "备注（comments）",
        "hours": "工时（hours）",
        "assigned_to": "指派人",
        "start_date": "开始日期",
        "due_date": "结束日期",
        "custom_field:2": "来源（自定义字段 2，17=内部 / 16=外部）",
        "custom_field:30": "评分（自定义字段 30）",
        "custom_field:25": "审核人（自定义字段 25）",
    },
}

DEFAULT_PERSONAL = {
    "version": 1,
    "note": "个人习惯层：企业层仍生效，这里只做追加/覆盖；删除本文件即回到只用企业规则",
    "time_log": {"extra_require": []},
    "transitions": {},
    "limits": {},
    "defaults": {},
}

def path(profile: str | None = None) -> Path:
    """企业层规则跟着企业走：同一台 Redmine 一份，换实例就是另一份。

    未迁移前旧位置 `<home>/rules.json` 仍会回落读取，保证升级瞬间不掉规则。
    """
    from lib import config as cfglib
    prof = cfglib.resolve_profile(profile)
    cfglib.ensure_layout(prof)      # 顺带把「先离线、后配网址」留下的 _unbound 搬进来
    site_rules = cfglib.profile_site(prof) / RULES_FILE
    if site_rules.exists():
        return site_rules
    legacy = cfglib.home_dir() / RULES_FILE
    if legacy.exists():
        return legacy
    return site_rules

def personal_path(profile: str | None = None) -> Path:
    """个人规则按身份分文件：不同用户的默认活动/单日上限不该互相影响。"""
    from lib import config as cfglib
    prof = cfglib.resolve_profile(profile)
    cfglib.ensure_layout(prof)
    return cfglib.profile_file(prof, PERSONAL_FILE)

def _read(p: Path, kind: str) -> dict | None:
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        raise ValueError(f"{kind} 解析失败: {e}") from e
    return data if isinstance(data, dict) else {}

def load_enterprise() -> dict | None:
    return _read(path(), "rules.json")

def load_personal() -> dict | None:
    return _read(personal_path(), "rules.personal.json")

def _merge_require(base: dict, over: dict, key: str) -> dict:
    """合并 time_log / transitions.<状态> 这类 require 结构。"""
    out = dict(base or {})
    over = over or {}
    if "require" in over:
        out["require"] = list(over.get("require") or [])
    if over.get("extra_require"):
        cur = list(out.get("require") or [])
        for k in over["extra_require"]:
            if k not in cur:
                cur.append(k)
        out["require"] = cur
    for k, v in over.items():
        if k not in ("require", "extra_require"):
            out[k] = v
    return out

def merge(ent: dict | None, per: dict | None) -> dict | None:
    """企业层 + 个人层 → 生效规则。两层都没有返回 None（=不校验）。"""
    if not ent and not per:
        return None
    out = copy.deepcopy(ent or {"version": 1})
    per = per or {}
    if "time_log" in per:
        out["time_log"] = _merge_require(out.get("time_log"), per.get("time_log"), "time_log")
    if "transitions" in per:
        table = dict(out.get("transitions") or {})
        for status, rule in (per.get("transitions") or {}).items():
            merged = _merge_require(table.get(status), rule, status)
            if "trackers" in rule:
                tb = dict(((table.get(status) or {}).get("trackers")) or {})
                for tname, trule in (rule.get("trackers") or {}).items():
                    tb[tname] = _merge_require(tb.get(tname), trule, tname)
                merged["trackers"] = tb
            table[status] = merged
        out["transitions"] = table
    for k in ("limits", "defaults", "labels"):
        if k in per:
            out[k] = {**(out.get(k) or {}), **(per.get(k) or {})}
    out["_layers"] = {"enterprise": bool(ent), "personal": bool(per)}
    return out

def load() -> dict | None:
    """读生效规则（企业层合并个人层）；都没有返回 None。"""
    return merge(load_enterprise(), load_personal())

def save_defaults(force: bool = False) -> tuple[Path, bool]:
    """写入企业层默认规则；已存在且未 force 时不覆盖。返回 (路径, 是否新写)。"""
    from lib import config as cfglib
    p = path()
    if p.exists() and not force:
        return p, False
    cfglib.ensure_layout(cfglib.resolve_profile())
    p.write_text(json.dumps(DEFAULT_RULES, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p, True

def save_personal(force: bool = False) -> tuple[Path, bool]:
    """写入个人层模板；已存在且未 force 时不覆盖。"""
    from lib import config as cfglib
    p = personal_path()
    if p.exists() and not force:
        return p, False
    cfglib.ensure_layout(cfglib.resolve_profile())
    p.write_text(json.dumps(DEFAULT_PERSONAL, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p, True

def describe() -> dict:
    """给 `rules show` 用：生效规则 + 两层来源 + 从哪来的键。"""
    ent = load_enterprise()
    per = load_personal()
    active = merge(ent, per)
    origin: dict[str, str] = {}
    if ent:
        for k in (ent.get("time_log") or {}).get("require") or []:
            origin[f"time_log.{k}"] = "enterprise"
        for st, rule in (ent.get("transitions") or {}).items():
            for k in rule.get("require") or []:
                origin[f"transitions.{st}.{k}"] = "enterprise"
            for tn, trule in (rule.get("trackers") or {}).items():
                for k in (trule.get("require") or []) + (trule.get("extra_require") or []):
                    origin[f"transitions.{st}·{tn}.{k}"] = "enterprise"
    if per:
        for k in ((per.get("time_log") or {}).get("require") or []) + \
                 ((per.get("time_log") or {}).get("extra_require") or []):
            origin[f"time_log.{k}"] = "personal"
        for st, rule in (per.get("transitions") or {}).items():
            for k in (rule.get("require") or []) + (rule.get("extra_require") or []):
                origin[f"transitions.{st}.{k}"] = "personal"
            for tn, trule in (rule.get("trackers") or {}).items():
                for k in (trule.get("require") or []) + (trule.get("extra_require") or []):
                    origin[f"transitions.{st}·{tn}.{k}"] = "personal"
        for k in (per.get("limits") or {}):
            origin[f"limits.{k}"] = "personal"
    return {"active": active, "enterprise": ent, "personal": per,
            "enterprise_path": str(path()), "personal_path": str(personal_path()),
            "origin": origin}

KNOWN_FIELDS = {"issue", "activity", "comment", "hours",
                "assigned_to", "start_date", "due_date"}

def validate_against_cache(rules: dict | None, statuses: list, trackers: list,
                           fields: list) -> list[dict]:
    """规则里的状态名 / 跟踪器名 / 字段 id 是否还在实例里存在。

    rules.json 只写名字和 id，真正的对象在 cache 里；管理员改名或删字段后，
    规则会「静默不命中」——这里主动对一遍，早发现。
    """
    if not rules:
        return []
    out: list[dict] = []
    status_names = {s.get("name") for s in statuses or []}
    tracker_names = {t.get("name") for t in trackers or []}
    field_ids = {int(f.get("id", 0)) for f in fields or []}

    def _check_key(kind: str, key: str, where: str):
        if key in KNOWN_FIELDS:
            return
        if key.startswith("custom_field:"):
            try:
                cid = int(key.split(":", 1)[1])
            except ValueError:
                out.append({"kind": "bad_field", "where": where, "key": key,
                            "message": f"{key} 不是合法的 custom_field:<id>"})
                return
            if field_ids and cid not in field_ids:
                out.append({"kind": "unknown_field", "where": where, "key": key,
                            "message": f"自定义字段 {cid} 在实例里已不存在"})
            return
        out.append({"kind": "unknown_field", "where": where, "key": key,
                    "message": f"未知字段写法 {key}"})

    for key in (rules.get("time_log") or {}).get("require") or []:
        _check_key("time_log", key, "time_log")
    for st, rule in (rules.get("transitions") or {}).items():
        if status_names and st not in status_names:
            out.append({"kind": "unknown_status", "where": "transitions", "key": st,
                        "message": f"状态「{st}」在实例里已不存在（改名了？）"})
        for key in rule.get("require") or []:
            _check_key("transitions", key, f"transitions.{st}")
        for tn, trule in (rule.get("trackers") or {}).items():
            if tn != "*" and tracker_names and tn not in tracker_names:
                out.append({"kind": "unknown_tracker", "where": f"transitions.{st}",
                            "key": tn, "message": f"跟踪器「{tn}」在实例里已不存在"})
            for key in (trule.get("require") or []) + (trule.get("extra_require") or []):
                _check_key("transitions", key, f"transitions.{st}·{tn}")
    return out

def _label(rules: dict, key: str) -> str:
    return (rules.get("labels") or {}).get(key) or key

def _present(payload: dict, current: dict, key: str) -> bool:
    """字段是否有值：先看本次要写的 payload，再看当前对象。"""
    if key.startswith("custom_field:"):
        cid = int(key.split(":", 1)[1])
        for cf in payload.get("custom_fields") or []:
            if int(cf.get("id", 0)) == cid and str(cf.get("value") or "").strip():
                return True
        for cf in current.get("custom_fields") or []:
            if int(cf.get("id", 0)) == cid and str(cf.get("value") or "").strip():
                return True
        return False
    if key == "assigned_to":
        return bool(payload.get("assigned_to_id")) or bool((current.get("assigned_to") or {}).get("id"))
    if key in ("start_date", "due_date"):
        return bool(payload.get(key)) or bool(current.get(key))
    return bool(payload.get(key))

def check_time_log(te: dict, rules: dict | None) -> list[str]:
    """工时提交前的必填校验，返回缺失项的中文说明。"""
    if not rules:
        return []
    req = ((rules.get("time_log") or {}).get("require")) or []
    missing = []
    for key in req:
        if key == "issue":
            if not te.get("issue_id"):
                missing.append(_label(rules, "issue"))
        elif key == "activity":
            if not te.get("activity_id"):
                missing.append(_label(rules, "activity"))
        elif key == "comment":
            if not str(te.get("comments") or "").strip():
                missing.append(_label(rules, "comment"))
        elif key == "hours":
            if not te.get("hours"):
                missing.append(_label(rules, "hours"))
    return missing

def daily_limit(rules: dict | None) -> float | None:
    """企业规定的单日工时上限（小时）；未配置返回 None。"""
    if not rules:
        return None
    try:
        v = (rules.get("limits") or {}).get("daily_hours")
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None

def defaults(rules: dict | None) -> dict:
    """个人层缺省值（如 {"activity": "开发"}），供 CLI 补默认。"""
    return dict((rules or {}).get("defaults") or {})

def transition_rule(rules: dict | None, target_name: str,
                    tracker: str | None = None) -> tuple[list[str], str | None]:
    """取目标状态该跟踪器适用的必填项与展示名。返回 (require 列表, 命中的规则名)。"""
    if not rules:
        return [], None
    base = (rules.get("transitions") or {}).get(target_name)
    if not base:
        return [], None
    block = None
    label = target_name
    trackers = base.get("trackers") or {}
    if tracker and tracker in trackers:
        block, label = trackers[tracker], f"{target_name}·{tracker}"
    elif tracker and "*" in trackers:
        block, label = trackers["*"], f"{target_name}·全部跟踪器"
    req = list((block or {}).get("require") or base.get("require") or [])
    for k in (block or {}).get("extra_require") or []:
        if k not in req:
            req.append(k)
    return req, label

def check_transition(target_name: str, current: dict, payload: dict,
                     rules: dict | None, tracker: str | None = None) -> tuple[list[str], str | None]:
    """状态流转前的必填校验。返回 (缺失项, 命中的规则名)。tracker 用于按跟踪器细分。"""
    req, label = transition_rule(rules, target_name, tracker)
    if not label:
        return [], None
    missing = [_label(rules, k) for k in req if not _present(payload, current, k)]
    return missing, label
