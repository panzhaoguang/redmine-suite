# -*- coding: utf-8 -*-
"""输出契约与渲染。

契约：
  成功: {"ok": true,  "data": ..., "meta": {...}}
  失败: {"ok": false, "error": {"code","message","status","hint","errors"}}

stdout 只出 JSON/Markdown（AI 消费），人类可读的提示走 stderr。
日志/错误输出一律过 mask()，不泄露 API Key。
"""
from __future__ import annotations

import json
import re
import sys

_HEX40 = re.compile(r"\b[a-f0-9]{40}\b", re.IGNORECASE)


def mask(text: str, key_hint: str | None = None) -> str:
    """脱敏：替换 40 位 hex（Redmine key 特征）与完整 key。"""
    if not text:
        return text
    out = _HEX40.sub("***", text)
    if key_hint and len(key_hint) >= 8:
        out = out.replace(key_hint, "***" + key_hint[-4:])
    return out


def _mask_key_value(key_hint: str | None):
    if key_hint and len(key_hint) >= 8:
        return "***" + key_hint[-4:]
    return None


_SENSITIVE_KEYS = {"api_key", "password", "passwd", "token", "secret",
                   "client_cert_password", "api_token", "access_token"}


def redact(obj):
    """递归脱敏：把 api_key / password / token 一类的值替换成 ***。

    Redmine 的 /users/current.json 在管理员身份下会回传 api_key 明文，
    raw 端点也可能带出凭据，所以这一层必须在所有输出前无条件执行。
    """
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            masked = (isinstance(k, str) and k.lower() in _SENSITIVE_KEYS
                      and v not in (None, "", "-")
                      and not (isinstance(v, str) and v.startswith("***")))
            out[k] = "***" if masked else redact(v)
        return out
    return obj


def emit_ok(data, meta: dict | None = None, md: str | None = None,
            to_stderr: bool = False, compact: bool = False,
            quiet: bool = False) -> None:
    """按契约输出成功结果。md 非空时输出 Markdown（--md 模式），否则输出 JSON。

    compact=True 输出单行紧凑 JSON（省 token）；quiet=True 省略 meta，
    但 meta.warnings（权限降级/口径提示）任何时候都不能被静默，始终保留。
    输出前统一做凭据脱敏，任何路径都不会把 API Key 打到 stdout。
    """
    if md is not None:
        print(md)
        return
    data = redact(data)
    payload = {"ok": True, "data": data}
    if quiet:
        warnings = (meta or {}).get("warnings") or []
        if warnings:
            payload["meta"] = {"warnings": warnings}
    else:
        payload["meta"] = meta or {}
    stream = sys.stderr if to_stderr else sys.stdout
    if compact:
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                         default=str), file=stream)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str), file=stream)


def emit_error(err, to_stderr: bool = True) -> None:
    """按契约输出失败结果。"""
    payload = {"ok": False, "error": err.to_dict()}
    stream = sys.stderr if to_stderr else sys.stdout
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str), file=stream)


def warn(msg: str) -> None:
    print(f"[警告] {msg}", file=sys.stderr)


# ---------------------------------------------------------------- --md 渲染

def _esc(v) -> str:
    if v is None:
        return "-"
    s = str(v)
    return s.replace("|", "\\|").replace("\n", " ")


def md_table(headers: list[str], rows: list[list], title: str | None = None) -> str:
    lines = []
    if title:
        lines.append(f"## {title}")
        lines.append("")
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "|".join(["---"] * len(headers)) + "|")
    for r in rows:
        lines.append("| " + " | ".join(_esc(c) for c in r) + " |")
    return "\n".join(lines)


def pick(d: dict | None, *paths, default=None):
    """pick(issue, 'status', 'name') -> issue['status']['name']"""
    cur = d
    for p in paths:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(p)
        if cur is None:
            return default
    return cur if cur is not None else default


def _dig(obj, key: str, default=None):
    cur = obj
    for p in key.split("."):
        if not isinstance(cur, dict):
            return default
        cur = cur.get(p)
        if cur is None:
            return default
    return cur


def restrict_fields(data, fields: list[str]) -> object:
    """字段投影：只保留指定字段，支持 a.b 取嵌套值（缺失填 null）。

    列表 -> 每元素投影；字典 -> 直接投影；其他原样返回。
    """
    if not fields:
        return data

    def one(item):
        if not isinstance(item, dict):
            return item
        out = {}
        for f in fields:
            if "." in f:
                out[f] = _dig(item, f)
            else:
                out[f] = item.get(f)
        return out

    if isinstance(data, list):
        return [one(x) for x in data]
    return one(data)


def truncate_descriptions(obj, limit: int | None):
    """递归截断 description 字段（issue 详情/列表最费 token 的部分）。

    limit=None 或 <=0 时原样返回；截断后保留前缀并标注原文长度。
    """
    if not limit or limit <= 0:
        return obj
    if isinstance(obj, list):
        return [truncate_descriptions(x, limit) for x in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "description" and isinstance(v, str) and len(v) > limit:
                out[k] = v[:limit] + f"…(已截断，原文 {len(v)} 字，--full 查看完整)"
            else:
                out[k] = truncate_descriptions(v, limit)
        return out
    return obj


def brief_issue(issue: dict, journal_keep: int = 3, desc_limit: int = 300) -> dict:
    """issue show --brief：标题级摘要 + 最近 N 条评论，替代整包原始对象。"""
    journals = issue.get("journals") or []
    notes = [
        {
            "user": pick(j, "user", "name", default=str(pick(j, "user", "id", default="?"))),
            "on": j.get("created_on"),
            "notes": (j.get("notes") or "")[:desc_limit],
        }
        for j in journals if (j.get("notes") or "").strip()
    ][-journal_keep:]
    desc = issue.get("description") or ""
    return {
        "id": issue.get("id"),
        "subject": issue.get("subject"),
        "status": pick(issue, "status", "name"),
        "tracker": pick(issue, "tracker", "name"),
        "assigned_to": pick(issue, "assigned_to", "name", default="未指派"),
        "priority": pick(issue, "priority", "name"),
        "due_date": issue.get("due_date"),
        "done_ratio": issue.get("done_ratio"),
        "updated_on": issue.get("updated_on"),
        "parent": pick(issue, "parent", "id"),
        "description": desc if len(desc) <= desc_limit
                       else desc[:desc_limit] + f"…(已截断，原文 {len(desc)} 字)",
        "journals_total": len(journals),
        "journals_last": notes,
    }


def fmt_issue_row(issue: dict) -> list:
    return [
        f"#{issue.get('id')}",
        pick(issue, "status", "name", default="?"),
        pick(issue, "tracker", "name", default="?"),
        f"{issue.get('done_ratio', 0)}%",
        pick(issue, "assigned_to", "name", default="未指派"),
        issue.get("subject", ""),
        issue.get("due_date") or "-",
    ]
