# -*- coding: utf-8 -*-
"""内置 `--jq` 子集：不依赖外部 jq 二进制，只实现 agent 真正常用的那部分。

支持：
  .                    原样
  .a.b / .["a b"]      取字段
  .[0] / .[-1]         取下标（负数从尾部）
  .[] / .a[]           展开数组或对象的值
  a | b                管道
  length / keys        数组/对象/字符串长度、对象键
  @csv / @tsv          把数组渲染成一行 CSV/TSV（含转义）

不支持：算术、条件、group_by 等。表达式解析错误在发请求前就报错（JQ_INVALID），
避免「命令已经改完数据才发现过滤写错」。
"""
from __future__ import annotations

import json

from .errors import EXIT_USAGE, RedmineError

_SENTINEL = object()


def _bad(msg: str, expr: str, hint: str | None = None):
    raise RedmineError(
        "JQ_INVALID", f"--jq 表达式无效: {msg}（表达式: {expr}）",
        hint=hint or ("只支持 .a.b / .[0] / .[] / 管道 | / [a, b] 数组构造 / "
                      "length / keys / @csv / @tsv"),
        exit_code=EXIT_USAGE)


def _split_top(expr: str) -> list[str]:
    """按顶层 '|' 切分（方括号/引号内的 | 不算）。"""
    parts, buf, depth, quote = [], [], 0, None
    for ch in expr:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "[(":
            depth += 1
            buf.append(ch)
        elif ch in "])":
            depth -= 1
            buf.append(ch)
        elif ch == "|" and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return [p for p in parts if p != ""]


def _parse_path(stage: str, expr: str) -> list[tuple[str, object]]:
    """把 `.a.b[0][]` 解析成 [("key","a"),("key","b"),("index",0),("iter",None)]。"""
    ops: list[tuple[str, object]] = []
    i = 0
    if stage.startswith("."):
        i = 1
    while i < len(stage):
        ch = stage[i]
        if ch == ".":
            i += 1
            continue
        if ch == "[":
            close = stage.find("]", i)
            if close < 0:
                _bad("方括号未闭合", expr)
            body = stage[i + 1:close].strip()
            if body == "":
                ops.append(("iter", None))
            elif body.startswith(("\"", "'")):
                ops.append(("key", body[1:-1]))
            else:
                try:
                    ops.append(("index", int(body)))
                except ValueError:
                    _bad(f"下标不是整数: {body}", expr)
            i = close + 1
            continue
        j = i
        while j < len(stage) and stage[j] not in ".[":
            j += 1
        name = stage[i:j]
        if not name:
            _bad(f"无法解析: {stage}", expr)
        ops.append(("key", name))
        i = j
    return ops


def _apply_ops(value, ops, expr: str) -> list:
    cur = [value]
    for kind, arg in ops:
        nxt = []
        for v in cur:
            if kind == "key":
                if isinstance(v, dict):
                    nxt.append(v.get(arg))
                else:
                    _bad(f"对非对象取字段 .{arg}（当前值类型: {type(v).__name__}）", expr,
                         hint="issue list 默认是摘要投影，status/tracker/priority/"
                              "assigned_to 已经是名称字符串，直接用 .status；"
                              "要原始对象结构在命令后加 --full")
            elif kind == "index":
                if isinstance(v, list):
                    try:
                        nxt.append(v[arg])
                    except IndexError:
                        nxt.append(None)
                else:
                    _bad(f"对非数组取下标 [{arg}]", expr)
            else:  # iter
                if isinstance(v, list):
                    nxt.extend(v)
                elif isinstance(v, dict):
                    nxt.extend(v.values())
                elif v is None:
                    pass
                else:
                    _bad("对非数组使用 .[]", expr)
        cur = nxt
    return cur


def _csv_cell(v) -> str:
    if v is None:
        return ""
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    if any(c in s for c in ',"\n'):
        s = '"' + s.replace('"', '""') + '"'
    return s


def _split_commas(inner: str) -> list[str]:
    parts, buf, depth, quote = [], [], 0, None
    for ch in inner:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "[(":
            depth += 1
            buf.append(ch)
        elif ch in "])":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def compile_expr(expr: str):
    """编译成 stage 列表；表达式非法立刻抛 JQ_INVALID。"""
    if not expr or not expr.strip():
        _bad("空表达式", expr)
    stages = []
    for part in _split_top(expr.strip()):
        if part in ("length", "keys", "@csv", "@tsv"):
            stages.append(("func", part))
        elif part.startswith("[") and part.endswith("]") and not part.startswith(".["):
            # 数组构造：[.id, .subject] —— 每个元素是一条子表达式
            stages.append(("array", [compile_expr(sub) for sub in _split_commas(part[1:-1])]))
        elif part.startswith("."):
            stages.append(("path", _parse_path(part, expr)))
        elif part.startswith("[\""):
            stages.append(("path", _parse_path("." + part, expr)))
        else:
            _bad(f"不支持的片段: {part}", expr)
    return stages


def run(expr: str, data):
    """执行表达式，返回结果列表（每个元素单独一行输出）。"""
    stages = compile_expr(expr)
    cur = [data]
    for kind, payload in stages:
        if kind == "path":
            cur = _apply_ops_multi(cur, payload, expr)
        elif kind == "array":
            cur = [[(_run_compiled(sub, v, expr) or [None])[0] for sub in payload] for v in cur]
        else:
            cur = [_call(payload, v, expr) for v in cur]
    return cur


def _run_compiled(stages, data, expr):
    cur = [data]
    for kind, payload in stages:
        if kind == "path":
            cur = _apply_ops_multi(cur, payload, expr)
        elif kind == "array":
            cur = [[(_run_compiled(sub, v, expr) or [None])[0] for sub in payload] for v in cur]
        else:
            cur = [_call(payload, v, expr) for v in cur]
    return cur


def _apply_ops_multi(values, ops, expr):
    out = []
    for v in values:
        out.extend(_apply_ops(v, ops, expr))
    return out


def _call(name: str, v, expr: str):
    if name == "length":
        if v is None:
            return 0
        if isinstance(v, (list, dict, str)):
            return len(v)
        _bad("length 作用于不支持的类型", expr)
    if name == "keys":
        if isinstance(v, dict):
            return sorted(v.keys())
        if isinstance(v, list):
            return list(range(len(v)))
        _bad("keys 作用于非对象/数组", expr)
    if name in ("@csv", "@tsv"):
        if not isinstance(v, list):
            _bad(f"{name} 需要数组", expr)
        sep = "," if name == "@csv" else "\t"
        if name == "@csv":
            return sep.join(_csv_cell(x) for x in v)
        return sep.join("" if x is None else
                        (x if isinstance(x, str) else json.dumps(x, ensure_ascii=False))
                        for x in v)
    _bad(f"未知函数 {name}", expr)


def render(results) -> str:
    """字符串裸输出，其余紧凑 JSON，一行一个。"""
    lines = []
    for r in results:
        if isinstance(r, str):
            lines.append(r)
        else:
            lines.append(json.dumps(r, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)
