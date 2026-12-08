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


def emit_ok(data, meta: dict | None = None, md: str | None = None,
            to_stderr: bool = False) -> None:
    """按契约输出成功结果。md 非空时输出 Markdown（--md 模式），否则输出 JSON。"""
    if md is not None:
        print(md)
        return
    payload = {"ok": True, "data": data, "meta": meta or {}}
    stream = sys.stderr if to_stderr else sys.stdout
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
