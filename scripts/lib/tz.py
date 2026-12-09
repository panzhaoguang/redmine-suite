# -*- coding: utf-8 -*-
"""时区口径：客户端时区、服务器时区、以及「服务器今天」。

为什么需要：
  Redmine 的 `spent_on` 默认取**服务器所在时区**的今天，而客户端 `date.today()`
  取本地时区。两边跨日时（客户端 UTC+8、服务器 UTC），查重窗口会错一天，
  表现为「以为没记过 → 又写一条」。

策略（内部单服务器场景，够用且不猜）：
  1. 服务器时区在 `config` 里记一次：`rmx config update --server-tz +08:00`；
  2. 每次成功报工（未显式给 spent_on）把服务端回填的 spent_on 记到 `cache/tz.json`，
     这是**实测值**，TTL 24h，用来校正配置漂移；
  3. 两者都没有时退回本地日期，并在输出 meta 标 `tz_source=local-assumed`，不假装确定。
"""
from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TZ_CACHE = "tz.json"
TTL = 86400          # 服务器日期观测有效期：1 天，过期重新测
_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])?\s*(\d{1,2})(?::?(\d{2}))?$", re.I)

def parse_offset(text: str | None) -> int | None:
    """把 '+08:00' / '8' / 'UTC-5' / '+0530' 解析成分钟偏移；无法解析返回 None。"""
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    if s.upper() in ("UTC", "GMT", "Z"):
        return 0
    m = _OFFSET_RE.match(s)
    if not m:
        return None
    sign = -1 if m.group(1) == "-" else 1
    hours = int(m.group(2))
    minutes = int(m.group(3) or 0)
    if hours > 14 or minutes > 59:
        return None
    return sign * (hours * 60 + minutes)

def format_offset(minutes: int) -> str:
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"

def client_info() -> dict:
    """客户端本地时区：偏移、名字、本地日期。"""
    now = datetime.now().astimezone()
    off = int(now.utcoffset().total_seconds() // 60)
    return {
        "offset": format_offset(off),
        "offset_minutes": off,
        "name": now.tzname() or "",
        "today": now.date().isoformat(),
    }

def _state_path(profile: str | None = None) -> Path:
    """服务器时区属于企业（同一台 Redmine 只有一个月时区），放企业目录。"""
    from lib import config as cfglib
    prof = cfglib.resolve_profile(profile)
    d = cfglib.profile_site(prof) / cfglib.CACHE_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d / TZ_CACHE

def _read_state(profile: str | None = None) -> dict:
    p = _state_path(profile)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}

def _write_state(data: dict, profile: str | None = None) -> None:
    from lib import config as cfglib
    cfglib.ensure_dirs()
    p = _state_path(profile)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)

def record_observed(server_date: str, source: str = "time-log",
                    profile: str | None = None) -> None:
    """记录一次实测：服务端回填的 spent_on 就是「服务器今天」。"""
    if not server_date:
        return
    state = _read_state(profile)
    state["observed"] = {"server_date": server_date, "ts": int(time.time()), "source": source}
    state["client"] = client_info()
    _write_state(state, profile)

def server_offset(cfg: dict) -> tuple[int | None, str]:
    """服务器 UTC 偏移（分钟）与来源：config / observed / none。"""
    configured = parse_offset(cfg.get("server_tz"))
    if configured is not None:
        return configured, "config"
    state = _read_state(cfg.get("profile")).get("observed") or {}
    if state and int(time.time()) - int(state.get("ts", 0)) < TTL:
        # 由「观测到的服务器日期」反推偏移量级：仅当可能跨日时用作提示，不作精确偏移
        return None, "observed"
    return None, "none"

def server_today(cfg: dict) -> tuple[date, str]:
    """服务器「今天」与来源。优先级：config 偏移 > 24h 内实测 > 本地日期。"""
    configured = parse_offset(cfg.get("server_tz"))
    if configured is not None:
        return (datetime.now(timezone.utc) + timedelta(minutes=configured)).date(), "config"
    state = _read_state(cfg.get("profile")).get("observed") or {}
    if state and int(time.time()) - int(state.get("ts", 0)) < TTL:
        try:
            seen = date.fromisoformat(state["server_date"])
        except (KeyError, ValueError):
            seen = None
        if seen:
            # 观测当天的本地 UTC 日期 -> 之后按 UTC 天数推进
            utc_now = datetime.now(timezone.utc).date()
            seen_utc = datetime.fromtimestamp(int(state["ts"]), timezone.utc).date()
            return seen + timedelta(days=(utc_now - seen_utc).days), "observed"
    return date.today(), "local-assumed"

def status(cfg: dict) -> dict:
    """给 doctor / meta timezone 用的一致性快照。"""
    c = client_info()
    off, src = server_offset(cfg)
    s_today, t_src = server_today(cfg)
    info = {
        "client": c,
        "server": {
            "offset": format_offset(off) if off is not None else None,
            "source": src,
            "today": s_today.isoformat(),
            "today_source": t_src,
        },
        "same_day": c["today"] == s_today.isoformat(),
        "offset_configured": off is not None,
        "observed": _read_state().get("observed"),
    }
    if off is None:
        info["server"]["guess_from_observed"] = (src == "observed")
    return info
