# -*- coding: utf-8 -*-
"""Redmine 数值解析：兼容 6.0.0/6.0.1 把 hours 返回成分数串（如 "8/1"、"1/4"）的历史行为。

支持的形态：
  0.25        -> float/int
  "0.25"      -> str 数字
  "8/1"       -> Rational 分数串
  "1/4"       -> Rational 分数串
  None / ""   -> None
"""
from __future__ import annotations

import fractions
from decimal import Decimal


def parse_hours(value) -> float | None:
    """把 Redmine hours 字段解析为 float（小时）。非法值返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    # 分数串 "8/1"
    if "/" in s:
        try:
            num, den = s.split("/", 1)
            return float(fractions.Fraction(int(num.strip()), int(den.strip())))
        except (ValueError, ZeroDivisionError):
            return None
    try:
        return float(Decimal(s))
    except Exception:
        return None


def sum_hours(values) -> float:
    """累加一批 hours 值，忽略无法解析的项。"""
    total = 0.0
    for v in values:
        h = parse_hours(v)
        if h is not None:
            total += h
    return round(total, 2)


def fmt_hours(value) -> str:
    """人类可读的小时数：整数不带小数点。"""
    h = parse_hours(value)
    if h is None:
        return "-"
    if h == int(h):
        return str(int(h))
    return f"{h:g}"
