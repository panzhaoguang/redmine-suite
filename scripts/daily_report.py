#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""daily_report — 每日耗时日报，一步输出可直接交付的 Markdown。

用法:
  py -3 daily_report.py                          # 今天
  py -3 daily_report.py --date 2026-11-18        # 指定某天
  py -3 daily_report.py --from ... --to ...      # 区间
  py -3 daily_report.py --json                   # 结构化输出（供程序消费）

设计目标：把「拉数据 -> 聚合 -> 识别登记不足 -> 写报告」固化为程序，
调用方一条命令拿到完整结果，无需逐条阅读原始记录，显著减少 token 消耗。

分组规则：
  - 命中产品线关键词的项目，同一产品线内子项目合并，但各产品线彼此独立；
  - 其余项目（含「其他」）一律单独列示，不做合并。
  全部表格按工时从大到小排列。
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from collections import defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import audit, config as cfglib, num, output
from lib.client import RedmineClient
from lib.errors import RedmineError

# 产品线归并：项目名包含任一关键词 -> 归入该产品线。
# EMS/VPP 等子项目并入所属产品线；不同产品线各自成行，不合并为一个「产品线」。
PRODUCT_LINE_RULES = [
    ("IEMS产品线", ["IEMS产品线", "园区IEMS", "城市IEMS", "建筑IEMS"]),
    ("交易与VPP产品线", ["交易和虚拟电厂", "电网VPP平台", "聚合商VPP"]),
    ("规划产品", ["规划产品"]),
    ("预测产品", ["预测产品"]),
    ("仿真软件", ["仿真软件"]),
    ("能碳系列产品", ["能碳系列", "企业能碳管理", "区域/政府能碳管理", "电碳"]),
]

# 备注过于笼统的判定：精确命中这些短语，或长度过短且无有效信息。
GENERIC_COMMENTS = {
    "开发", "页面开发", "文档修改", "会议", "开会", "调试", "修改测试",
    "测试", "其他", "整体测试", "线上业务沟通", "内部例会（长期有效）",
    "外部会议（长期有效）", "项目例会，评审原型",
}

OTHER_PROJECT_KEY = "没有合适项目"


def product_line(project_name: str) -> str | None:
    for line, keys in PRODUCT_LINE_RULES:
        if any(k in project_name for k in keys):
            return line
    return None


def split_tasks(comment: str) -> int:
    """估算一条备注里堆了多少件事：分隔符 + 序号标记。"""
    if not comment:
        return 0
    sep = len(re.findall(r"[;；]", comment))
    numbered = len(re.findall(r"\d+[、.．)）]", comment))
    return max(sep + 1, numbered)


def is_generic(comment: str) -> bool:
    c = (comment or "").strip()
    if not c:
        return True
    if c in GENERIC_COMMENTS:
        return True
    # 极短且不含任何数字/英文字母（多为「修改页面」这类空话）
    return len(c) <= 5 and not re.search(r"[A-Za-z0-9]", c)


def build_report(entries: list[dict], comment_len: int = 60) -> tuple[str, dict]:
    total_h = round(sum(num.parse_hours(e.get("hours")) or 0 for e in entries), 2)
    users = {output.pick(e, "user", "name") or "?" for e in entries}
    projects_raw = {output.pick(e, "project", "name") or "?" for e in entries}

    # ---- 按项目/产品线聚合：项目 -> 人 -> {hours, comments}
    proj: dict[str, dict[str, dict]] = defaultdict(lambda: defaultdict(lambda: {"h": 0.0, "c": []}))
    act: dict[str, float] = defaultdict(float)
    act_n: dict[str, int] = defaultdict(int)
    per_user: dict[str, dict] = defaultdict(lambda: {"h": 0.0, "n": 0, "c": []})

    for e in entries:
        pname = output.pick(e, "project", "name") or "?"
        line = product_line(pname)
        key = line or pname
        uname = output.pick(e, "user", "name") or "?"
        h = num.parse_hours(e.get("hours")) or 0.0
        c = (e.get("comments") or "").strip()
        proj[key][uname]["h"] = round(proj[key][uname]["h"] + h, 2)
        if c:
            proj[key][uname]["c"].append(c)
        a = output.pick(e, "activity", "name") or "?"
        act[a] = round(act[a] + h, 2)
        act_n[a] += 1
        per_user[uname]["h"] = round(per_user[uname]["h"] + h, 2)
        per_user[uname]["n"] += 1
        per_user[uname]["c"].append(c)

    # ---- 登记不足识别
    issues: dict[str, list[dict]] = defaultdict(list)
    for e in entries:
        uname = output.pick(e, "user", "name") or "?"
        pname = output.pick(e, "project", "name") or "?"
        aname = output.pick(e, "activity", "name") or "?"
        c = (e.get("comments") or "").strip()
        h = num.parse_hours(e.get("hours")) or 0.0
        base = {"name": uname, "hours": h, "project": pname, "comment": c}
        if OTHER_PROJECT_KEY in pname:
            issues["项目归属不当"].append(base)
        if aname == "其他":
            issues["活动选「其他」"].append(base)
        if is_generic(c):
            issues["备注过于笼统"].append(base)
        if split_tasks(c) >= 2 or len(c) > comment_len * 1.8:
            issues["单条堆多项工作"].append(base)
    for uname, v in per_user.items():
        if v["n"] == 1 and v["h"] >= 8:
            issues["满8h仅1条"].append({"name": uname, "hours": v["h"],
                                      "project": "-", "comment": "-"})

    # ---- 渲染 Markdown
    L: list[str] = []
    L.append(f"# 耗时日报（{entries[0].get('spent_on') if entries else '-'}）")
    L.append("")
    L.append(f"**总览**：{len(users)} 人 · {len(entries)} 条 · {num.fmt_hours(total_h)} 工时 · "
             f"{len(projects_raw)} 个项目（{sum(1 for p in projects_raw if product_line(p))} 个归入产品线）")
    L.append("")

    L.append("## 一、工作性质分布（工时降序）")
    L.append("")
    L.append("| 活动 | 工时 | 条数 | 占比 |")
    L.append("|---|---:|---:|---:|")
    for a, h in sorted(act.items(), key=lambda kv: -kv[1]):
        L.append(f"| {a} | {num.fmt_hours(h)} | {act_n[a]} | {h / total_h * 100:.1f}% |" if total_h else f"| {a} | {num.fmt_hours(h)} | {act_n[a]} | - |")
    L.append("")

    L.append("## 二、项目 / 产品线明细（工时降序）")
    L.append("")
    L.append("| 项目 / 产品线 | 工时 | 人数 | 主要人员及工作 |")
    L.append("|---|---:|---:|---|")
    for key, people in sorted(proj.items(), key=lambda kv: -sum(v["h"] for v in kv[1].values())):
        ph = round(sum(v["h"] for v in people.values()), 2)
        parts = []
        for uname, v in sorted(people.items(), key=lambda kv: -kv[1]["h"]):
            cs = []
            for c in v["c"]:
                cs.append(c if len(c) <= comment_len else c[:comment_len] + "…")
            parts.append(f"**{uname} {num.fmt_hours(v['h'])}**：" + "；".join(cs))
        L.append(f"| {key} | {num.fmt_hours(ph)} | {len(people)} | " + "<br>".join(parts) + " |")
    L.append("")

    L.append("## 三、登记待改进人员（点名）")
    L.append("")
    L.append("| 问题类型 | 涉及人员 |")
    L.append("|---|---|")
    for kind in ["项目归属不当", "活动选「其他」", "备注过于笼统", "单条堆多项工作", "满8h仅1条"]:
        rows = issues.get(kind, [])
        if not rows:
            continue
        names: dict[str, str] = {}
        for r in rows:
            names[r["name"]] = names.get(r["name"], "") + f"{num.fmt_hours(r['hours'])} "
        L.append(f"| {kind}（{len(rows)}条/{len(names)}人） | " +
                 "、".join(f"{n}({h.strip()})" for n, h in names.items()) + " |")
    L.append("")

    data = {
        "date": entries[0].get("spent_on") if entries else None,
        "people": len(users), "entries": len(entries), "hours": total_h,
        "projects": len(projects_raw),
        "by_activity": [{"activity": a, "hours": h, "entries": act_n[a]}
                        for a, h in sorted(act.items(), key=lambda kv: -kv[1])],
        "by_project": [
            {"project": k, "hours": round(sum(v["h"] for v in ppl.values()), 2),
             "people": [{"name": u, "hours": v["h"], "comments": v["c"]}
                        for u, v in sorted(ppl.items(), key=lambda kv: -kv[1]["h"])]}
            for k, ppl in sorted(proj.items(), key=lambda kv: -sum(v["h"] for v in kv[1].values()))
        ],
        "issues": {k: v for k, v in issues.items()},
    }
    return "\n".join(L), data


def main() -> int:
    ap = argparse.ArgumentParser(description="每日耗时日报（一步输出完整 Markdown）")
    ap.add_argument("--date", help="YYYY-MM-DD，默认今天")
    ap.add_argument("--from", dest="from_date", help="起始日期 YYYY-MM-DD")
    ap.add_argument("--to", dest="to_date", help="结束日期 YYYY-MM-DD")
    ap.add_argument("--comment-len", type=int, default=60, help="备注展示长度，超出截断")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON 而非 Markdown")
    ap.add_argument("--profile", help="配置档名")
    ap.add_argument("--as", dest="as_user", help="管理员代查")
    args = ap.parse_args()

    try:
        cfg_loaded = cfglib.load_profile(getattr(args, "profile", None))
        cfg = cfg_loaded["config"]
        problems = cfglib.validate_profile(cfg, need_key=True)
        if problems:
            raise RedmineError("CONFIG_INCOMPLETE", "；".join(problems), exit_code=EXIT_AUTH)
        client = RedmineClient(cfg)
        if getattr(args, "as_user", None):
            client.set_switch_user(args.as_user)

        if args.from_date or args.to_date:
            params = {}
            if args.from_date:
                params["from"] = args.from_date
            if args.to_date:
                params["to"] = args.to_date
        else:
            params = {"spent_on": args.date or date.today().isoformat()}

        t0 = time.time()
        entries, meta = client.get_all("/time_entries.json", params)
        audit.log(cmd="daily_report", method="GET", path="/time_entries.json",
                  params=params, ok=True, duration_ms=int((time.time() - t0) * 1000),
                  api_key=getattr(client, "api_key", None))
        for e in entries:
            e["hours_value"] = num.parse_hours(e.get("hours"))
        md, data = build_report(entries, args.comment_len)
        if args.json:
            output.emit_ok(data, meta)
        else:
            output.emit_ok(data, meta, md=md)
        return 0
    except RedmineError as err:
        output.emit_error(err)
        return err.exit_code
    except Exception as err:  # noqa: BLE001
        output.emit_error(RedmineError("UNEXPECTED", str(err)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
