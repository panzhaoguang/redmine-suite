# -*- coding: utf-8 -*-
"""内置 `--jq` 子集：不依赖外部 jq 二进制，只实现 agent 真正常用的那部分。

支持：
  .                      原样
  .a.b / .["a b"]        取字段
  .[0] / .[-1]           取下标（负数从尾部）
  .[0:3]                 切片
  .[] / .a[]             展开数组或对象的值
  a | b                  管道
  a // b                 取第一个非 null 值（缺省兜底）
  select(.status=="新建") 过滤（== != > >= < <= and or not）
  map(.id) / sort_by(.x) / unique_by(.x) / join(", ") / first / last
  length / keys / type   数组/对象/字符串长度、对象键、类型名
  [.id, .subject]        数组构造
  "固定文本" / 数字 / true / false / null   字面量
  @csv / @tsv            把数组渲染成一行 CSV/TSV（含转义）

不支持：算术、正则、group_by、def 自定义函数。表达式解析错误在发请求前就报错
（JQ_INVALID），避免「命令已经改完数据才发现过滤写错」。
"""
from __future__ import annotations

import json

from .errors import EXIT_USAGE, RedmineError

_HINT = ("支持 .a.b / .[0] / .[0:3] / .[] / 管道 | / 备选 // / select(...) / "
         "map(...) / sort_by(...) / unique_by(...) / join(...) / first / last / "
         "length / keys / type / [a, b] / 字面量 / @csv / @tsv")


def _bad(msg: str, expr: str, hint: str | None = None):
    raise RedmineError(
        "JQ_INVALID", f"--jq 表达式无效: {msg}（表达式: {expr}）",
        hint=hint or _HINT,
        exit_code=EXIT_USAGE)


# ---------------------------------------------------------------- 切分工具

def _split_top(expr: str, op: str = "|") -> list[str]:
    """按顶层运算符切分（方括号/圆括号/引号内的不算）。"""
    parts, buf, depth, quote = [], [], 0, None
    i = 0
    while i < len(expr):
        ch = expr[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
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
        elif depth == 0 and expr.startswith(op, i):
            parts.append("".join(buf).strip())
            buf = []
            i += len(op)
            continue
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf).strip())
    return [p for p in parts if p != ""]


def _find_top(part: str, token: str) -> int:
    depth, quote = 0, None
    i = 0
    while i < len(part):
        ch = part[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        elif depth == 0 and part.startswith(token, i):
            return i
        i += 1
    return -1


def _find_cmp(part: str):
    """在顶层找比较运算符，返回 (位置, 运算符)，长的优先。"""
    for op in ("==", "!=", ">=", "<=", ">", "<"):
        idx = _find_top(part, op)
        if idx >= 0:
            return idx, op
    return -1, ""


# ---------------------------------------------------------------- 解析

def parse(expr: str):
    """把表达式解析成 AST；非法立刻抛 JQ_INVALID。"""
    e = expr.strip()
    if not e:
        _bad("空表达式", expr)

    # 管道优先级最低：a // b | c 等价于 (a // b) | c
    parts = _split_top(e, "|")
    if len(parts) > 1:
        return ("pipe", [parse(p) for p in parts])

    # 逗号：同一输入产生多个输出（a, b）——优先级高于管道，低于 //
    seq = _split_top(e, ",")
    if len(seq) > 1:
        return ("seq", [parse(x) for x in seq])

    alts = _split_top(e, "//")
    if len(alts) > 1:
        return ("alt", [parse(a) for a in alts])

    for kw, tag in ((" or ", "or"), (" and ", "and")):
        parts = _split_top(e, kw)
        if len(parts) > 1:
            return (tag, [parse(p) for p in parts])

    idx, op = _find_cmp(e)
    if idx >= 0:
        left = e[:idx].strip()
        right = e[idx + len(op):].strip()
        if not left or not right:
            _bad(f"比较运算缺少操作数: {e}", expr)
        return ("cmp", op, parse(left), parse(right))

    if e.startswith("not "):
        return ("not", parse(e[4:]))

    return _parse_stage(e, expr)


def _parse_stage(part: str, expr: str):
    if part in ("first", "last"):
        return ("firstlast", part)
    if part in ("length", "keys", "type", "@csv", "@tsv"):
        return ("func", part)
    if part in ("true", "false", "null"):
        return ("lit", {"true": True, "false": False, "null": None}[part])
    if part.startswith(("select(", "map(", "sort_by(", "unique_by(", "join(")):
        name, inner = part.split("(", 1)
        if not inner.endswith(")"):
            _bad(f"{name}( 括号未闭合", expr)
        inner = inner[:-1].strip()
        if name == "join":
            if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in "\"'":
                return ("join", inner[1:-1])
            _bad("join 需要字符串分隔符", expr)
        if not inner:
            _bad(f"{name}() 缺少参数", expr)
        return (name, parse(inner))
    if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'":
        return ("lit", part[1:-1])
    try:
        return ("lit", json.loads(part))
    except json.JSONDecodeError:
        pass
    if part.startswith("[") and part.endswith("]") and not part.startswith(".["):
        body = part[1:-1].strip()
        return ("array", [parse(sub) for sub in _split_top(body, ",")] if body else [])
    if part.startswith("."):
        return ("path", _parse_path(part, expr))
    if part.startswith("[\""):
        return ("path", _parse_path("." + part, expr))
    _bad(f"不支持的片段: {part}", expr)


def _parse_path(stage: str, expr: str) -> list[tuple]:
    ops: list[tuple] = []
    i = 1 if stage.startswith(".") else 0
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
            elif ":" in body:
                a, _, b = body.partition(":")
                try:
                    ops.append(("slice", (int(a) if a.strip() else None,
                                          int(b) if b.strip() else None)))
                except ValueError:
                    _bad(f"切片边界必须是整数: {body}", expr)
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


def compile_expr(expr: str):
    """编译（=解析并校验）；非法表达式在发请求前报错。"""
    return parse(expr)


# ---------------------------------------------------------------- 执行

def run(expr: str, data):
    """执行表达式，返回结果列表（每个元素单独一行输出）。"""
    return evaluate(compile_expr(expr), data, expr)


def evaluate(ast, value, expr: str) -> list:
    kind = ast[0]

    if kind == "seq":
        out = []
        for sub in ast[1]:
            out.extend(evaluate(sub, value, expr))
        return out

    if kind == "alt":
        for sub in ast[1]:
            out = [x for x in evaluate(sub, value, expr) if x is not None]
            if out:
                return out
        return [None]

    if kind == "or":
        for sub in ast[1]:
            if any(_truthy(x) for x in evaluate(sub, value, expr)):
                return [True]
        return [False]

    if kind == "and":
        for sub in ast[1]:
            if not any(_truthy(x) for x in evaluate(sub, value, expr)):
                return [False]
        return [True]

    if kind == "not":
        return [not any(_truthy(x) for x in evaluate(ast[1], value, expr))]

    if kind == "cmp":
        _, op, left, right = ast
        lv = evaluate(left, value, expr)
        rv = evaluate(right, value, expr)
        a = lv[0] if lv else None
        b = rv[0] if rv else None
        if op == "==":
            return [a == b]
        if op == "!=":
            return [a != b]
        try:
            if op == ">":
                return [a > b]
            if op == ">=":
                return [a >= b]
            if op == "<":
                return [a < b]
            return [a <= b]
        except TypeError:
            _bad(f"无法比较 {type(a).__name__} 与 {type(b).__name__}", expr)

    if kind == "pipe":
        cur = [value]
        for sub in ast[1]:
            nxt = []
            for v in cur:
                nxt.extend(evaluate(sub, v, expr))
            cur = nxt
        return cur

    if kind == "path":
        return _apply_ops([value], ast[1], expr)

    if kind == "lit":
        return [ast[1]]

    if kind == "array":
        # jq 语义：每个子表达式的输出流依次追加；单值保持原样，数组不展平
        out = []
        for sub in ast[1]:
            out.extend(evaluate(sub, value, expr))
        return [out]

    if kind == "func":
        return [_call(ast[1], value, expr)]

    if kind == "select":
        return [value] if any(_truthy(x) for x in evaluate(ast[1], value, expr)) else []

    if kind == "firstlast":
        if not isinstance(value, list):
            _bad(f"{ast[1]} 需要数组", expr)
        if not value:
            return [None]
        return [value[0] if ast[1] == "first" else value[-1]]

    if kind == "map":
        if not isinstance(value, list):
            _bad("map 需要数组", expr)
        out = []
        for item in value:
            out.extend(evaluate(ast[1], item, expr))
        return [out]

    if kind in ("sort_by", "unique_by"):
        if not isinstance(value, list):
            _bad(f"{kind} 需要数组", expr)
        keyed = []
        for item in value:
            res = evaluate(ast[1], item, expr)
            keyed.append((res[0] if res else None, item))
        keyed.sort(key=lambda kv: (kv[0] is None, "" if kv[0] is None else str(kv[0])))
        if kind == "sort_by":
            return [[item for _, item in keyed]]
        out, seen = [], set()
        for k, item in keyed:
            marker = json.dumps(k, ensure_ascii=False, sort_keys=True)
            if marker in seen:
                continue
            seen.add(marker)
            out.append(item)
        return [out]

    if kind == "join":
        if not isinstance(value, list):
            _bad("join 需要数组", expr)
        return [ast[1].join("" if v is None else
                            (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
                            for v in value)]

    _bad(f"未知节点 {kind}", expr)


def _truthy(v) -> bool:
    return not (v is None or v is False)


def _apply_ops(values, ops, expr: str) -> list:
    cur = list(values)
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
            elif kind == "slice":
                if not isinstance(v, list):
                    _bad("对非数组切片", expr)
                start, end = arg
                nxt.append(v[start:end])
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
    if name == "type":
        if v is None:
            return "null"
        return {bool: "boolean", int: "number", float: "number",
                str: "string", list: "array", dict: "object"}.get(type(v), "unknown")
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
