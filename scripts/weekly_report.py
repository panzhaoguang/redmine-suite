#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""weekly_report — 每周耗时周报，一步输出可直接交付的 Markdown（参照 daily_report）。

用法:
  py -3 weekly_report.py                        # 刚结束的完整周（上周一~周日）
  py -3 weekly_report.py --week-of 2026-11-18   # 指定日期所在周
  py -3 weekly_report.py --from ... --to ...    # 自定义区间
  py -3 weekly_report.py --json                 # 结构化输出（供程序消费）

比日报多两段：每日工时分布、人员工时排行；其余分组/登记不足规则与日报一致。
全部表格按工时从大到小排列（每日分布按日期升序）。
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import audit, config as cfglib, num, output
from lib.client import RedmineClient
from lib.errors import EXIT_AUTH, RedmineError
from daily_report import (OTHER_PROJECT_KEY, is_generic, product_line,
                          split_tasks)


def week_range(anchor: date) -> tuple[date, date]:
    """给定日期所在周的周一~周日。"""
    mon = anchor - timedelta(days=anchor.weekday())
    return mon, mon + timedelta(days=6)


def build_report(entries: list[dict], comment_len: int = 60) -> tuple[str, dict]:
    total_h = round(sum(num.parse_hours(e.get("hours")) or 0 for e in entries), 2)
    users = {output.pick(e, "user", "name") or "?" for e in entries}
    projects_raw = {output.pick(e, "project", "name") or "?" for e in entries}
    days = {e.get("spent_on") for e in entries if e.get("spent_on")}

    proj: dict[str, dict[str, dict]] = defaultdict(lambda: defaultdict(lambda: {"h": 0.0, "c": []}))
    act: dict[str, float] = defaultdict(float)
    act_n: dict[str, int] = defaultdict(int)
    per_day: dict[str, dict] = defaultdict(lambda: {"h": 0.0, "n": 0, "users": set()})
    per_user: dict[str, dict] = defaultdict(lambda: {"h": 0.0, "n": 0, "days": set(), "c": []})

    for e in entries:
        pname = output.pick(e, "project", "name") or "?"
        key = product_line(pname) or pname
        uname = output.pick(e, "user", "name") or "?"
        h = num.parse_hours(e.get("hours")) or 0.0
        c = (e.get("comments") or "").strip()
        d = e.get("spent_on") or "-"

        proj[key][uname]["h"] = round(proj[key][uname]["h"] + h, 2)
        if c:
            proj[key][uname]["c"].append(c)
        a = output.pick(e, "activity", "name") or "?"
        act[a] = round(act[a] + h, 2)
        act_n[a] += 1
        per_day[d]["h"] = round(per_day[d]["h"] + h, 2)
        per_day[d]["n"] += 1
        per_day[d]["users"].add(uname)
        per_user[uname]["h"] = round(per_user[uname]["h"] + h, 2)
        per_user[uname]["n"] += 1
        per_user[uname]["days"].add(d)
        per_user[uname]["c"].append(c)

    # ---- 登记不足识别（周维度：满8h仅1条按人+单日判断）
    issues: dict[str, list[dict]] = defaultdict(list)
    user_day: dict[tuple[str, str], dict] = defaultdict(lambda: {"h": 0.0, "n": 0})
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
        k = (uname, e.get("spent_on") or "-")
        user_day[k]["h"] = round(user_day[k]["h"] + h, 2)
        user_day[k]["n"] += 1
    for (uname, d), v in user_day.items():
        if v["n"] == 1 and v["h"] >= 8:
            issues["满8h仅1条"].append({"name": uname, "hours": v["h"],
                                        "project": "-", "comment": "-"})

    # ---- 渲染 Markdown
    L: list[str] = []
    L.append(f"# 耗时周报（{min(days) if days else '-'} ~ {max(days) if days else '-'}）")
    L.append("")
    L.append(f"**总览**：{len(users)} 人 · {len(entries)} 条 · {num.fmt_hours(total_h)} 工时 · "
             f"{len(projects_raw)} 个项目（{sum(1 for p in projects_raw if product_line(p))} 个归入产品线）· "
             f"{len(days)} 个有登记日")
    L.append("")

    L.append("## 一、每日工时分布（日期升序）")
    L.append("")
    L.append("| 日期 | 工时 | 条数 | 人数 |")
    L.append("|---|---:|---:|---:|")
    for d in sorted(per_day):
        v = per_day[d]
        L.append(f"| {d} | {num.fmt_hours(v['h'])} | {v['n']} | {len(v['users'])} |")
    L.append("")

    L.append("## 二、工作性质分布（工时降序）")
    L.append("")
    L.append("| 活动 | 工时 | 条数 | 占比 |")
    L.append("|---|---:|---:|---:|")
    for a, h in sorted(act.items(), key=lambda kv: -kv[1]):
        pct = f"{h / total_h * 100:.1f}%" if total_h else "-"
        L.append(f"| {a} | {num.fmt_hours(h)} | {act_n[a]} | {pct} |")
    L.append("")

    L.append("## 三、项目 / 产品线明细（工时降序）")
    L.append("")
    L.append("| 项目 / 产品线 | 工时 | 人数 | 主要人员及工作 |")
    L.append("|---|---:|---:|---|")
    for key, people in sorted(proj.items(), key=lambda kv: -sum(v["h"] for v in kv[1].values())):
        ph = round(sum(v["h"] for v in people.values()), 2)
        parts = []
        for uname, v in sorted(people.items(), key=lambda kv: -kv[1]["h"]):
            cs = [c if len(c) <= comment_len else c[:comment_len] + "…" for c in v["c"]]
            parts.append(f"**{uname} {num.fmt_hours(v['h'])}**：" + "；".join(cs))
        L.append(f"| {key} | {num.fmt_hours(ph)} | {len(people)} | " + "<br>".join(parts) + " |")
    L.append("")

    L.append("## 四、人员工时排行（降序）")
    L.append("")
    L.append("| 人员 | 工时 | 条数 | 登记天数 |")
    L.append("|---|---:|---:|---:|")
    for uname, v in sorted(per_user.items(), key=lambda kv: -kv[1]["h"]):
        L.append(f"| {uname} | {num.fmt_hours(v['h'])} | {v['n']} | {len(v['days'])} |")
    L.append("")

    L.append("## 五、登记待改进人员（点名）")
    L.append("")
    L.append("| 问题类型 | 涉及人员 |")
    L.append("|---|---|")
    for kind in ["项目归属不当", "活动选「其他」", "备注过于笼统", "单条堆多项工作", "满8h仅1条"]:
        rows = issues.get(kind, [])
        if not rows:
            continue
        names: dict[str, float] = defaultdict(float)
        for r in rows:
            names[r["name"]] += r["hours"]
        L.append(f"| {kind}（{len(rows)}条/{len(names)}人） | " +
                 "、".join(f"{n}({num.fmt_hours(h)})" for n, h in
                          sorted(names.items(), key=lambda kv: -kv[1])) + " |")
    L.append("")

    data = {
        "from": min(days) if days else None, "to": max(days) if days else None,
        "people": len(users), "entries": len(entries), "hours": total_h,
        "projects": len(projects_raw), "active_days": len(days),
        "by_day": [{"day": d, "hours": per_day[d]["h"], "entries": per_day[d]["n"]}
                   for d in sorted(per_day)],
        "by_activity": [{"activity": a, "hours": h, "entries": act_n[a]}
                        for a, h in sorted(act.items(), key=lambda kv: -kv[1])],
        "by_project": [
            {"project": k, "hours": round(sum(v["h"] for v in ppl.values()), 2),
             "people": [{"name": u, "hours": v["h"], "comments": v["c"]}
                        for u, v in sorted(ppl.items(), key=lambda kv: -kv[1]["h"])]}
            for k, ppl in sorted(proj.items(), key=lambda kv: -sum(v["h"] for v in kv[1].values()))
        ],
        "by_user": [{"name": u, "hours": v["h"], "entries": v["n"], "days": len(v["days"])}
                    for u, v in sorted(per_user.items(), key=lambda kv: -kv[1]["h"])],
        "issues": {k: v for k, v in issues.items()},
    }
    return "\n".join(L), data


def main() -> int:
    ap = argparse.ArgumentParser(description="每周耗时周报（一步输出完整 Markdown）")
    ap.add_argument("--week-of", help="YYYY-MM-DD，取该日期所在周一~周日")
    ap.add_argument("--from", dest="from_date", help="起始日期 YYYY-MM-DD")
    ap.add_argument("--to", dest="to_date", help="结束日期 YYYY-MM-DD")
    ap.add_argument("--comment-len", type=int, default=60, help="备注展示长度，超出截断")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ap.add_argument("--profile", help="配置档名")
    ap.add_argument("--as", dest="as_user", help="管理员代查")
    args = ap.parse_args()

    try:
        if args.from_date or args.to_date:
            lo = args.from_date
            hi = args.to_date
        elif args.week_of:
            mon, sun = week_range(date.fromisoformat(args.week_of))
            lo, hi = mon.isoformat(), sun.isoformat()
        else:
            mon, sun = week_range(date.today() - timedelta(days=7))
            lo, hi = mon.isoformat(), sun.isoformat()

        cfg_loaded = cfglib.load_profile(getattr(args, "profile", None))
        cfg = cfg_loaded["config"]
        problems = cfglib.validate_profile(cfg, need_key=True)
        if problems:
            raise RedmineError("CONFIG_INCOMPLETE", "；".join(problems), exit_code=EXIT_AUTH)
        client = RedmineClient(cfg)
        if getattr(args, "as_user", None):
            client.set_switch_user(args.as_user)

        params = {}
        if lo:
            params["from"] = lo
        if hi:
            params["to"] = hi
        t0 = time.time()
        entries, meta = client.get_all("/time_entries.json", params)
        audit.log(cmd="weekly_report", method="GET", path="/time_entries.json",
                  params=params, ok=True, duration_ms=int((time.time() - t0) * 1000),
                  api_key=getattr(client, "api_key", None))
        for e in entries:
            e["hours_value"] = num.parse_hours(e.get("hours"))
        md, data = build_report(entries, args.comment_len)
        output.emit_ok(data, meta, md=None if args.json else md)
        return 0
    except RedmineError as err:
        output.emit_error(err)
        return err.exit_code
    except Exception as err:  # noqa: BLE001
        output.emit_error(RedmineError("UNEXPECTED", str(err)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
