#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包可分发产物：只含技能运行所需文件，排除仓库与开发资产。

用法:
  python3 dev/build_dist.py                 # 默认输出到 ~/redmine-suite-dist
  python3 dev/build_dist.py --out /tmp/pkg  # 指定输出目录

产物结构:
  redmine-suite-<version>.zip
    redmine-suite/SKILL.md
    redmine-suite/_meta.json
    redmine-suite/LICENSE          （如存在）
    redmine-suite/scripts/**
    redmine-suite/references/**
"""
from __future__ import annotations

import argparse
import hashlib
import os
import json
import sys
import zipfile
from pathlib import Path

SKILL_DIR = Path(__file__).absolute().parents[1]   # 不用 resolve()：避免落到 /runtime 镜像路径
NAME = "redmine-suite"

# 只打这些；未列出的（dev/、.git/、缓存、__pycache__）一律不进包
INCLUDE_DIRS = ("scripts", "references")
INCLUDE_FILES = ("SKILL.md", "_meta.json", "LICENSE", "LICENSE.txt")
EXCLUDE_NAMES = {"__pycache__", "_mock_state.json", ".DS_Store", "Thumbs.db"}
EXCLUDE_SUFFIX = {".pyc", ".pyo"}

def version() -> str:
    """版本号唯一来源：_meta.json（安装器/市场读它）。"""
    meta = SKILL_DIR / "_meta.json"
    if meta.is_file():
        return str(json.loads(meta.read_text(encoding="utf-8")).get("version") or "0.0.0")
    return "0.0.0"

def sync_skill_version(ver: str) -> bool:
    """把 _meta.json 的版本写回 SKILL.md frontmatter 的 version 行。

    两处必须同源：市场侧认 frontmatter，安装器与出包认 _meta.json。
    缺 version 行就插到 description 之后；有但不同就改。返回是否有改动。
    """
    import re
    skill = SKILL_DIR / "SKILL.md"
    text = skill.read_text(encoding="utf-8")
    m = re.match(r"^(---\n)(.*?)(\n---\n)", text, re.S)
    if not m:
        return False
    head, body, tail = m.group(1), m.group(2), m.group(3)
    if re.search(r"^version:.*$", body, re.M):
        new_body = re.sub(r"^version:.*$", f"version: {ver}", body, count=1, flags=re.M)
    else:
        new_body = body + f"\nversion: {ver}"
    if new_body == body:
        return False
    skill.write_text(head + new_body + tail + text[m.end():], encoding="utf-8")
    return True

def collect() -> list[Path]:
    files: list[Path] = []
    for name in INCLUDE_FILES:
        p = SKILL_DIR / name
        if p.is_file():
            files.append(p)
    for d in INCLUDE_DIRS:
        base = SKILL_DIR / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if p.name in EXCLUDE_NAMES or p.suffix in EXCLUDE_SUFFIX:
                continue
            files.append(p)
    return files

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="打包 redmine-suite 分发产物")
    ap.add_argument("--out", default=os.environ.get("REDMINE_DIST_DIR")
                    or str(Path.home() / "redmine-suite-dist"),
                    help="输出目录（默认 ~/redmine-suite-dist，可用 REDMINE_DIST_DIR 覆盖）")
    a = ap.parse_args(argv)

    ver = version()
    if sync_skill_version(ver):
        print(f"[dist] SKILL.md 的 version 已同步为 {ver}")

    files = collect()
    leaked = [p for p in files if p.name == ".local.env"]
    assert not leaked, ".local.env 是本机文件，不能进包"
    missing = [n for n in ("SKILL.md", "_meta.json") if not (SKILL_DIR / n).is_file()]
    if missing:
        print(f"[dist] 缺少必需文件: {missing}", file=sys.stderr)
        return 2
    if not any(p.name.startswith("LICENSE") for p in files):
        # 内部自用不设许可证；对外分发前需补齐（AI 提示，非阻断）
        print("[dist] 提示: 内部使用可不带 LICENSE；若对外发布需补", file=sys.stderr)

    ver = version()
    out_dir = Path(a.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{NAME}-{ver}.zip"

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            arc = f"{NAME}/{p.relative_to(SKILL_DIR).as_posix()}"
            if p.name == "rmx" or p.suffix == ".sh":
                # 入口脚本要带可执行位，解压后可直接跑
                zi = zipfile.ZipInfo(arc)
                zi.external_attr = (0o755 & 0xFFFF) << 16
                zi.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(zi, p.read_bytes())
            else:
                z.write(p, arc)

    digest = hashlib.sha256(target.read_bytes()).hexdigest()[:16]
    total = sum(p.stat().st_size for p in files)
    print(f"[dist] {target}")
    print(f"[dist] 文件 {len(files)} 个，源文件合计 {total/1024:.0f} KB，包体 {target.stat().st_size/1024:.0f} KB")
    print(f"[dist] sha256 前16位 {digest}")
    with zipfile.ZipFile(target) as z:
        names = z.namelist()
    bad = [n for n in names if "/.git/" in n or "/dev/" in n or "__pycache__" in n]
    if bad:
        print(f"[dist] 错误: 产物混入排除项 {bad[:3]}", file=sys.stderr)
        return 3
    print("[dist] 校验通过：无 .git / dev / __pycache__")
    return 0

if __name__ == "__main__":
    sys.exit(main())
