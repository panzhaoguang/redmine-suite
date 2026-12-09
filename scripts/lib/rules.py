# -*- coding: utf-8 -*-
"""企业实例的必填规则：本地预校验，避免把注定 422 的请求发出去。

为什么放在本地：
  Redmine 的必填是「服务器端配置」（自定义字段 required、工作流、甚至插件），
  不同公司不一样。Agent 拿到 422 只知道失败，不知道缺什么；在这里先判一次，
  就能直接说「改为已解决需要 评分(30) 与 审核人(25)」。

规则文件：`<home>/rules.json`（默认 ~/.redmine-suite/rules.json），纯 JSON，可直接编辑。
  不存在 = 不做本地预校验（脚本化场景仍然照常工作）。

结构：
  {
    "version": 1,
    "time_log": {"require": ["issue", "activity", "comment"]},
    "transitions": {
      "已排期": {"require": ["assigned_to", "start_date", "due_date"]},
      "已解决": {"require": ["custom_field:30", "custom_field:25"]}
    },
    "labels": {"custom_field:30": "评分", "custom_field:25": "审核人"}
  }

本文件由 AI 生成（2.14.0），需人工复核。
"""
from __future__ import annotations

import json
from pathlib import Path

RULES_FILE = "rules.json"

DEFAULT_RULES = {
    "version": 1,
    "note": "企业与实例相关：改这里即可，保存后下一次调用立即生效；删除本文件则关闭本地预校验",
    "time_log": {"require": ["issue", "activity", "comment"]},
    "transitions": {
        "已排期": {"require": ["assigned_to", "start_date", "due_date"]},
        "已解决": {"require": ["custom_field:30", "custom_field:25"]},
    },
    "limits": {"daily_hours": 12},
    "labels": {
        "issue": "issue（问题）",
        "activity": "活动（activity，如 开发/测试）",
        "comment": "备注（comments）",
        "assigned_to": "指派人",
        "start_date": "开始日期",
        "due_date": "结束日期",
        "custom_field:30": "评分（自定义字段 30）",
        "custom_field:25": "审核人（自定义字段 25）",
    },
}


def path() -> Path:
    from lib import config as cfglib
    return cfglib.home_dir() / RULES_FILE


def load() -> dict | None:
    """读规则；文件不存在返回 None（表示不校验）。损坏时抛 ValueError 由调用方转成错误。"""
    p = path()
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        raise ValueError(f"rules.json 解析失败: {e}") from e
    return data if isinstance(data, dict) else {}


def save_defaults(force: bool = False) -> tuple[Path, bool]:
    """写入默认规则；已存在且未 force 时不覆盖。返回 (路径, 是否新写)。"""
    from lib import config as cfglib
    p = path()
    if p.exists() and not force:
        return p, False
    cfglib.ensure_dirs()
    p.write_text(json.dumps(DEFAULT_RULES, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p, True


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


def check_transition(target_name: str, current: dict, payload: dict,
                     rules: dict | None) -> tuple[list[str], str | None]:
    """状态流转前的必填校验。返回 (缺失项, 命中的规则状态名)。"""
    if not rules:
        return [], None
    table = rules.get("transitions") or {}
    rule = table.get(target_name)
    if not rule:
        return [], None
    missing = [_label(rules, k) for k in (rule.get("require") or [])
               if not _present(payload, current, k)]
    return missing, target_name
