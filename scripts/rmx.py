#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rmx — Redmine 套件统一 CLI 入口（仅 parser 与分发）。

用法: scripts/rmx <command> ... [--md|--json] [--compact] [--profile NAME] [--dry-run] [--yes]

输出契约:
  成功 {"ok": true, "data": ..., "meta": {...}}
  失败 {"ok": false, "error": {"code","message","status","hint","errors"}}（stderr）

代码结构（2.13.2 拆分，便于定位）:
  lib/cli.py     共享层（客户端、确认门禁、审计、归一、输出）
  cmd/config.py  config / cert / mtls / setup / doctor
  cmd/project.py me、project *
  cmd/issue.py   issue *
  cmd/time.py    time *
  cmd/misc.py    attachments / search / wiki / resolve / cache / query / meta / raw
  本文件         全局参数抽取、parser、main
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import errors as errmod, jq as jqlib, localenv, output, resolve as resolvelib
from lib.errors import RedmineError

EXIT_USAGE = errmod.EXIT_USAGE

from cmd.config import (
    cmd_config_init,
    cmd_config_default,
    cmd_config_rename,
    cmd_config_show,
    cmd_config_test,
    cmd_config_rm,
    cmd_profiles,
    cmd_config_update,
    cmd_cert_from_p12,
    cmd_mtls_setup,
    cmd_setup,
    cmd_doctor,
)
from cmd.project import (
    cmd_me,
    cmd_project_list,
    cmd_project_show,
    cmd_project_info,
    cmd_project_update,
    cmd_project_members,
    cmd_project_versions,
)
from cmd.issue import (
    cmd_issue_list,
    cmd_issue_show,
    cmd_issue_create,
    cmd_issue_update,
    cmd_issue_transition,
    cmd_issue_subtask,
    cmd_issue_close,
    cmd_issue_reopen,
    cmd_issue_assign,
    cmd_issue_comment,
)
from cmd.time import (
    cmd_time_list,
    cmd_time_log,
    cmd_time_update,
)
from cmd.misc import (
    cmd_issue_attach,
    cmd_issue_delete,
    cmd_time_delete,
    cmd_attachment_get,
    cmd_attachment_download,
    cmd_attachment_upload,
    cmd_attachment_delete,
    cmd_search,
    cmd_wiki_list,
    cmd_wiki_show,
    cmd_wiki_save,
    cmd_wiki_delete,
    cmd_resolve,
    cmd_cache,
    cmd_query_list,
    cmd_meta,
    cmd_profile,
    cmd_rules,
    cmd_raw,
)
from lib.cli import (
    audit_call,
)

def _common_options(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """占位：全局参数由 main() 的 _extract_globals 预提取，此处不重复定义。"""
    return p

GLOBAL_FLAG = ("--md", "--dry-run", "--yes", "--json",
               "--compact", "--quiet", "--full", "--brief", "--refresh")
GLOBAL_VALUE = ("--profile", "--as", "--fields", "--max-desc", "--timeout",
                "--jq", "-q", "-o")

_DASH_OFFSET = ("--server-tz",)   # 取值可能以 - 开头，argparse 会误判成选项

def _glue_dash_values(argv: list) -> list:
    """把 `--server-tz -12:00` 粘成 `--server-tz=-12:00`，否则 argparse 报缺参。"""
    out, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a in _DASH_OFFSET and i + 1 < len(argv) and argv[i + 1][:1] in "+-" and argv[i + 1][1:2].isdigit():
            out.append(f"{a}={argv[i + 1]}")
            i += 2
        else:
            out.append(a)
            i += 1
    return out

def _extract_globals(argv: list) -> tuple[dict, list]:
    """把可出现在任意位置的全局参数抽出来，剩余交给子命令 parser。"""
    argv = _glue_dash_values(argv)
    g: dict = {}
    rest: list = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in GLOBAL_FLAG:
            g[a] = True
            i += 1
        elif a in GLOBAL_VALUE:
            if i + 1 >= len(argv):
                raise RedmineError("BAD_ARGUMENTS", f"全局参数 {a} 缺少取值",
                                   hint=f"用法: {a} <值>", exit_code=EXIT_USAGE)
            g[a] = argv[i + 1]
            i += 2
        else:
            rest.append(a)
            i += 1
    return g, rest

class _Parser(argparse.ArgumentParser):
    """argparse 默认错误是「纯文本 + exit 2」，破坏 JSON 契约；这里改成结构化错误。"""

    def error(self, message):  # noqa: D401
        raise RedmineError(
            "BAD_ARGUMENTS", message,
            hint=f"运行 `{self.prog} --help` 查看可用参数；子命令用 `{self.prog} <cmd> --help`",
            exit_code=EXIT_USAGE)

def build_parser() -> argparse.ArgumentParser:
    """基础操作：认证/证书、项目查询与基本信息修改、成员/版本、问题查改建流转与子任务、
    耗时查记改、meta、raw。"""
    parser = _Parser(
        prog="rmx", description="Redmine CLI（认证与证书 / 项目 / 问题 / 耗时 / 附件 / 搜索 / wiki）")
    sub = parser.add_subparsers(dest="cmd")

    # ---------------- config：认证 ----------------
    sc = sub.add_parser("config", help="认证配置（地址 / API Key / CA / 客户端证书）")
    psub = sc.add_subparsers(dest="config_cmd")
    p1 = psub.add_parser("init")
    p1.add_argument("--url")
    p1.add_argument("--api-key-stdin", action="store_true",
                    help="API Key 从 stdin 读（自动清洗混入的控制字符；echo <key> | rmx config init --api-key-stdin）")
    p1.add_argument("--ca-bundle", help="自签/企业 CA 证书（PEM，可含证书链）")
    p1.add_argument("--no-verify-tls", action="store_true",
                    help="关闭 TLS 校验（不推荐，doctor 会标 fail）")
    p1.add_argument("--client-cert", help="mTLS 客户端证书 PEM（含私钥或配合 --client-key）")
    p1.add_argument("--client-key", help="mTLS 客户端私钥 PEM（证书已含私钥时可省略）")
    p1.add_argument("--client-cert-pass-stdin", action="store_true",
                    help="客户端证书密码从 stdin 读（加密私钥才需要）")
    p1.set_defaults(func=cmd_config_init)
    p2 = psub.add_parser("show")
    p2.add_argument("--show-source", action="store_true", default=False)
    p2.set_defaults(func=cmd_config_show)
    p3 = psub.add_parser("test")
    p3.set_defaults(func=cmd_config_test)
    p4 = psub.add_parser("rm")
    p4.set_defaults(func=cmd_config_rm)
    pd = psub.add_parser("default", help="看/设默认身份（写进 config.json，程序启动即可读到）")
    pd.add_argument("name", nargs="?", help="要设为默认的身份名；不带则只查看")
    pd.add_argument("--clear", action="store_true", help="取消默认身份（回到「唯一身份/--profile」规则）")
    pd.set_defaults(func=cmd_config_default)
    pn = psub.add_parser("rename", help="重命名身份：改配置键 + 搬目录 + 迁凭据")
    pn.add_argument("new", help="新身份名（建议用 Redmine login，如 panzhaoguang）")
    pn.add_argument("--from", dest="old", help="被改的身份名（默认当前解析出的身份）")
    pn.set_defaults(func=cmd_config_rename)
    p5 = psub.add_parser("profiles")
    p5.set_defaults(func=cmd_profiles)
    pu = psub.add_parser("update", help="变更地址/Key/CA证书/客户端证书/TLS（交互式，回车保持不变）")
    pu.add_argument("--url")
    pu.add_argument("--ca-bundle")
    pu.add_argument("--ca-clear", action="store_true", help="清除 CA 证书")
    vt = pu.add_mutually_exclusive_group()
    vt.add_argument("--verify-tls", dest="verify_tls", action="store_true", default=None)
    vt.add_argument("--no-verify-tls", dest="verify_tls", action="store_false")
    pu.add_argument("--api-key-stdin", action="store_true",
                    help="新 Key 从 stdin 读（echo <key> | rmx config update --api-key-stdin）")
    pu.add_argument("--client-cert", help="mTLS 客户端证书 PEM（含私钥或配合 --client-key）")
    pu.add_argument("--client-key", help="mTLS 客户端私钥 PEM")
    pu.add_argument("--client-cert-clear", action="store_true", help="清除客户端证书配置")
    pu.add_argument("--client-cert-pass-stdin", action="store_true",
                    help="客户端证书密码从 stdin 读（空串表示清除已存密码）")
    pu.add_argument("--default-project", dest="default_project",
                    help="默认项目 id / identifier / 名称：issue create 与 issue/time list 不传 --project 时使用")
    pu.add_argument("--clear-default-project", dest="clear_default_project",
                    action="store_true", help="清除默认项目")
    pu.add_argument("--server-tz",
                    help="Redmine 服务器时区，决定 spent_on 的「今天」：+08:00 / UTC+8 / 8")
    pu.add_argument("--agent-cache-days", dest="agent_cache_days", type=float,
                    help="Agent 直接读缓存可接受的天数（默认 7；只影响提醒，rmx 仍按 1 小时取数）")
    pu.add_argument("--clear-agent-cache-days", dest="clear_agent_cache_days",
                    action="store_true", help="恢复默认 7 天")
    pu.add_argument("--display-name", dest="display_name",
                    help="中文名/显示名（只用于输出可读性，如 潘昭光）")
    pu.add_argument("--clear-display-name", dest="clear_display_name",
                    action="store_true", help="清除显示名")
    pu.add_argument("--site-name", dest="site_name",
                    help="企业中文名，写进 config.json 的 sites.<企业>（如 太原安泰智能科技）")
    pu.add_argument("--site-note", dest="site_note",
                    help="企业备注（同样写 sites.<企业>，可与 --site-name 一起用）")
    pu.add_argument("--clear-server-tz", dest="clear_server_tz", action="store_true",
                    help="清除服务器时区记录（退回本地日期口径）")
    pu.set_defaults(func=cmd_config_update)

    # ---------------- cert / mtls：证书 ----------------
    pc = sub.add_parser("cert", help="客户端证书辅助命令（mTLS）")
    pcsub = pc.add_subparsers(dest="cert_cmd")
    pf = pcsub.add_parser("from-p12",
                          help="把 PKCS#12/pfx 转成 PEM（证书+私钥同文件，内部调 openssl）")
    pf.add_argument("p12", help="p12/pfx 文件路径")
    pf.add_argument("--out", help="输出 PEM 路径（默认 <配置目录>/certs/client.pem，绝不写入 skill 目录）")
    pf.add_argument("--pass-stdin", action="store_true", help="p12 密码从 stdin 读")
    pf.add_argument("--legacy", action="store_true",
                    help="强制 -legacy（一般无需指定，程序会自动识别 RC2/3DES 老算法）")
    pf.set_defaults(func=cmd_cert_from_p12)

    pm = sub.add_parser("mtls", help="一步配置 mTLS 客户端证书（p12 → PEM → 挂载 → 验证）")
    pm.add_argument("p12", help="p12/pfx 文件路径")
    pm.add_argument("--out", help="输出 PEM 路径（默认 <配置目录>/certs/client.pem）")
    pm.add_argument("--pass-stdin", action="store_true", help="p12 密码从 stdin 读")
    pm.set_defaults(func=cmd_mtls_setup)

    # ---------------- setup / doctor / me ----------------
    psu = sub.add_parser("setup", help="首次配置引导（非 TTY 时输出 agent 引导步骤）")
    psu.add_argument("--force", action="store_true", help="已配置时仍重新引导")
    psu.add_argument("--non-interactive", action="store_true", help="非交互模式，输出引导步骤")
    psu.set_defaults(func=cmd_setup)
    sub.add_parser("doctor", help="自检：配置/凭据/TLS/mTLS/认证/权限/版本").set_defaults(func=cmd_doctor)
    sub.add_parser("me", help="我是谁（login/id/是否管理员）").set_defaults(func=cmd_me)

    # ---------------- project：查询 ----------------
    p = sub.add_parser("project", help="项目查询与基本信息/成员/版本")
    psub = p.add_subparsers(dest="project_cmd")
    p1 = psub.add_parser("list")
    p1.add_argument("--status")
    p1.add_argument("--include")
    p1.add_argument("--limit", type=int, help="取前 N 条（默认 25）")
    p1.add_argument("--all", action="store_true", help="翻页拉全量（项目多时体积大）")
    p1.set_defaults(func=cmd_project_list)
    p2 = psub.add_parser("show")
    p2.add_argument("id", help="项目 id 或 identifier")
    p2.add_argument("--include")
    p2.set_defaults(func=cmd_project_show)
    pinfo = psub.add_parser("info", help="项目配置包：基础/跟踪器/模块/分类/成员/版本（缓存 1h）")
    pinfo.add_argument("id", help="项目 id / identifier / 名称")
    pinfo.add_argument("--section", help="只取一段：basic/trackers/modules/categories/members/versions")
    pinfo.set_defaults(func=cmd_project_info)
    ppu = psub.add_parser("update", help="修改项目基本信息（PUT /projects/:id.json，需管理权限）")
    ppu.add_argument("id", help="项目 id")
    ppu.add_argument("--name")
    ppu.add_argument("--desc", help="项目描述")
    ppu.add_argument("--is-public", dest="is_public", action="store_true", default=None)
    ppu.add_argument("--no-is-public", dest="is_public", action="store_false")
    ppu.add_argument("--inherit-members", dest="inherit_members", action="store_true", default=None)
    ppu.add_argument("--no-inherit-members", dest="inherit_members", action="store_false")
    ppu.set_defaults(func=cmd_project_update)
    p3 = psub.add_parser("members", help="项目成员与角色（GET /projects/:id/memberships.json）")
    p3.add_argument("id", help="项目 id")
    p3.add_argument("--with-users", action="store_true", help="额外探测 /users.json 是否可访问")
    p3.set_defaults(func=cmd_project_members)
    p4 = psub.add_parser("versions", help="版本/里程碑列表（GET /projects/:id/versions.json）")
    p4.add_argument("id", help="项目 id")
    p4.add_argument("--status", help="open/locked/closed/*")
    p4.set_defaults(func=cmd_project_versions)

    # ---------------- issue：查 / 建 / 改 / 流转 ----------------
    p = sub.add_parser("issue", help="问题查询与增改（写操作走 --dry-run → --yes）")
    psub = p.add_subparsers(dest="issue_cmd")
    p1 = psub.add_parser("list")
    p1.add_argument("--project")
    p1.add_argument("--status", help="open(默认)/closed/*/具体状态id")
    p1.add_argument("--assigned", help="用户 id 或 me")
    p1.add_argument("--tracker", help="跟踪器 id 或名称")
    p1.add_argument("--priority", help="优先级 id 或名称")
    p1.add_argument("--parent")
    p1.add_argument("--updated-since", help="YYYY-MM-DD 或 ISO 时间戳")
    p1.add_argument("--due-before")
    p1.add_argument("--fixed-version", dest="fixed_version",
                    help="fixed_version_id（数字）或 me/none")
    p1.add_argument("--cf", action="append", help="自定义字段过滤: <字段id>=<值>")
    p1.add_argument("--query", help="用已存查询（id 或名称，如 A0-我进行中的问题）；自带条件，冲突参数会被忽略")
    p1.add_argument("--sort")
    p1.add_argument("--include", help="列表仅支持 attachments,relations")
    p1.add_argument("--no-subproject", action="store_true", help="排除子项目（subproject_id=!*）")
    p1.add_argument("--all", action="store_true", help="自动翻页拉全量")
    p1.add_argument("--limit", type=int)
    p1.set_defaults(func=cmd_issue_list)
    p2 = psub.add_parser("show")
    p2.add_argument("id", type=int)
    p2.add_argument("--include", default="attachments,relations")
    p2.set_defaults(func=cmd_issue_show)
    p3 = psub.add_parser("create")
    _add_issue_fields(p3, create=True)
    p3.set_defaults(func=cmd_issue_create)
    p4 = psub.add_parser("update")
    p4.add_argument("id", type=int)
    _add_issue_fields(p4, create=False)
    p4.add_argument("--clear-assignee", action="store_true")
    p4.set_defaults(func=cmd_issue_update)
    p5 = psub.add_parser("transition", help="改状态（自动校验工作流 allowed_statuses；--ids 批量）")
    p5.add_argument("id", type=int, nargs="?")
    p5.add_argument("--ids", help="批量：逗号分隔的 issue id，如 10772,10773")
    p5.add_argument("--to", required=True, help="目标状态 id 或名称")
    p5.add_argument("--note")
    p5.add_argument("--assignee", help="流转同时指派：id / login / 姓名 / me")
    p5.add_argument("--start-date", dest="start_date", help="流转同时设开始日期 YYYY-MM-DD")
    p5.add_argument("--due-date", dest="due_date", help="流转同时设结束日期 YYYY-MM-DD")
    p5.add_argument("--cf", action="append",
                    help="流转同时设自定义字段 <字段id>=<值>（如 30=5 评分、25=77 审核人）")
    p5.set_defaults(func=cmd_issue_transition)
    pc1 = psub.add_parser("close", help="关闭问题（按工作流选一个 is_closed 状态）")
    pc1.add_argument("id", type=int)
    pc1.add_argument("--note")
    pc1.add_argument("--status", help="指定关闭状态 id 或名称")
    pc1.set_defaults(func=cmd_issue_close)
    pc2 = psub.add_parser("reopen", help="重新打开（选一个非关闭状态）")
    pc2.add_argument("id", type=int)
    pc2.add_argument("--note")
    pc2.add_argument("--status", help="指定目标状态 id 或名称")
    pc2.set_defaults(func=cmd_issue_reopen)
    pc3 = psub.add_parser("assign", help="改指派人（--assignee 姓名/login/id/me）")
    pc3.add_argument("id", type=int)
    pc3.add_argument("--assignee", required=True)
    pc3.add_argument("--note")
    pc3.set_defaults(func=cmd_issue_assign)
    pc4 = psub.add_parser("comment", help="只加一条备注，不改其他字段")
    pc4.add_argument("id", type=int)
    pc4.add_argument("--note", required=True)
    pc4.add_argument("--private", action="store_true", help="私有备注")
    pc4.set_defaults(func=cmd_issue_comment)
    p6 = psub.add_parser("subtask", help="建子任务（parent_issue_id，POST /issues.json）")
    p6.add_argument("--parent", type=int, required=True)
    p6.add_argument("--subject", required=True)
    p6.add_argument("--project", type=int, help="默认继承父任务项目")
    p6.add_argument("--tracker", type=int)
    p6.add_argument("--assignee", type=int)
    p6.add_argument("--desc")
    p6.set_defaults(func=cmd_issue_subtask)
    p7 = psub.add_parser("attach", help="上传本地文件并关联到问题")
    p7.add_argument("id", type=int)
    p7.add_argument("--file", action="append", required=True, help="可重复")
    p7.add_argument("--content-type", dest="content_type",
                    default="application/octet-stream")
    p7.set_defaults(func=cmd_issue_attach)
    p8 = psub.add_parser("delete", help="删除问题（不可恢复）")
    p8.add_argument("id", type=int)
    p8.set_defaults(func=cmd_issue_delete)

    # ---------------- time：查 / 记 ----------------
    p = sub.add_parser("time", help="耗时查询与登记")
    psub = p.add_subparsers(dest="time_cmd")
    p1 = psub.add_parser("list")
    _add_time_filters(p1)
    p1.add_argument("--group", help="按群组/部门汇总（名称或 id）：逐成员查再合并，必须配时间范围")
    p1.set_defaults(func=cmd_time_list)
    p3 = psub.add_parser("log", help="登记一条耗时（先 --dry-run 预览）")
    p3.add_argument("--issue", type=int)
    p3.add_argument("--project", type=int)
    p3.add_argument("--hours", type=float, help="单条模式必填；用 --batch 时不需要")
    p3.add_argument("--spent-on", dest="spent_on", help="YYYY-MM-DD，默认今天")
    p3.add_argument("--activity", help="活动 id 或名称（开发/测试…；无默认活动时必填）")
    p3.add_argument("--comment", help="≤255 字符")
    p3.add_argument("--user", help="代他人报工：id / login / 姓名 / me（需相应权限）")
    p3.add_argument("--batch", help="批量报工：JSON 文件路径或 - 读 stdin（数组，元素含 issue/hours/activity/comment/spent_on）")
    dg = p3.add_mutually_exclusive_group()
    dg.add_argument("--dedupe", dest="dedupe", action="store_true", default=None,
                    help="写入前查重：同人同日同工时（同活动/同备注）已存在则跳过；批量模式默认开启")
    dg.add_argument("--no-dedupe", dest="dedupe", action="store_false",
                    help="批量模式也强制写进去（确实要记两条）")
    p3.set_defaults(func=cmd_time_log)
    p4 = psub.add_parser("update", help="修改单条耗时（PUT /time_entries/:id.json，先取原值对比）")
    p4.add_argument("id", type=int)
    p4.add_argument("--hours", type=float)
    p4.add_argument("--spent-on", dest="spent_on", help="YYYY-MM-DD")
    p4.add_argument("--activity", type=int)
    p4.add_argument("--issue", type=int, help="改挂到其他 issue")
    p4.add_argument("--comment", help="≤255 字符")
    p4.add_argument("--user", type=int, help="改归属人（需相应权限）")
    p4.set_defaults(func=cmd_time_update)
    p5 = psub.add_parser("delete", help="删除耗时（不可恢复）")
    p5.add_argument("id", type=int)
    p5.set_defaults(func=cmd_time_delete)

    # ---------------- attachments：附件 ----------------
    pa = sub.add_parser("attachments", help="附件：元数据 / 下载 / 上传 / 删除")
    pasub = pa.add_subparsers(dest="attachment_cmd")
    a1 = pasub.add_parser("get", help="附件元数据（含 content_url）")
    a1.add_argument("id", type=int)
    a1.set_defaults(func=cmd_attachment_get)
    a2 = pasub.add_parser("download", help="下载附件（--path - 可直接流到 stdout）")
    a2.add_argument("id", type=int)
    a2.add_argument("-d", "--dir", help="保存目录（默认当前目录，文件名用服务端 filename）")
    a2.add_argument("--path", help="精确路径，或 - 表示写到 stdout")
    a2.add_argument("--clobber", action="store_true", help="覆盖已存在文件")
    a2.add_argument("--allow-hidden", action="store_true", help="允许保存以 . 开头的文件名")
    a2.set_defaults(func=cmd_attachment_download)
    a3 = pasub.add_parser("upload", help="只上传拿 token（一步关联用 issue attach）")
    a3.add_argument("file")
    a3.add_argument("--filename")
    a3.add_argument("--content-type", dest="content_type",
                    default="application/octet-stream")
    a3.set_defaults(func=cmd_attachment_upload)
    a4 = pasub.add_parser("delete", help="删除附件（不可恢复）")
    a4.add_argument("id", type=int)
    a4.set_defaults(func=cmd_attachment_delete)

    # ---------------- search：搜索 ----------------
    ps = sub.add_parser("search", help="搜索问题/wiki/新闻/消息（GET /search.json）")
    ps.add_argument("query")
    ps.add_argument("--scope", help="issues/wiki/news/messages/documents/changesets")
    ps.add_argument("--project", help="限定项目：id / identifier / 名称")
    ps.add_argument("--limit", type=int, default=25)
    ps.add_argument("--offset", type=int)
    ps.set_defaults(func=cmd_search)

    # ---------------- wiki：页面读写 ----------------
    pw = sub.add_parser("wiki", help="Wiki 页面读写")
    pwsub = pw.add_subparsers(dest="wiki_cmd")
    w1 = pwsub.add_parser("list", help="页面索引")
    w1.add_argument("project")
    w1.set_defaults(func=cmd_wiki_list)
    w2 = pwsub.add_parser("show", help="读页面正文")
    w2.add_argument("project")
    w2.add_argument("title")
    w2.set_defaults(func=cmd_wiki_show)
    w3 = pwsub.add_parser("save", help="写页面（存在则更新，不存在则新建）")
    w3.add_argument("project")
    w3.add_argument("title")
    w3.add_argument("--text")
    w3.add_argument("--text-file", dest="text_file")
    w3.add_argument("--text-stdin", dest="text_stdin", action="store_true")
    w3.add_argument("--comments", help="版本备注")
    w3.set_defaults(func=cmd_wiki_save)
    w4 = pwsub.add_parser("delete", help="删除页面（不可恢复）")
    w4.add_argument("project")
    w4.add_argument("title")
    w4.set_defaults(func=cmd_wiki_delete)

    # ---------------- resolve：名称 → id（最小输出） ----------------
    pr = sub.add_parser("resolve", help="名称→id 只回 {kind,id,name}，不为一个 id 拉整表")
    pr.add_argument("kind", choices=["project", "user", "group", "query"])
    pr.add_argument("value", help="id / identifier / 名称（唯一子串即可）")
    pr.add_argument("--project", help="解析 user/query 时的项目上下文（可选）")
    pr.set_defaults(func=cmd_resolve)

    # ---------------- cache：本地名单快照（agent 可直接读文件） ----------------
    pca = sub.add_parser("cache", help="本地名单缓存：查看/同步/取路径（agent 可直接 Read 文件）")
    pcasub = pca.add_subparsers(dest="cache_cmd")
    c1 = pcasub.add_parser("status", help="各缓存文件的条数、年龄、TTL")
    c1.set_defaults(func=cmd_cache)
    c2 = pcasub.add_parser("sync", help="强制刷新缓存（默认全部）")
    c2.add_argument("--only", help="只刷指定类型，逗号分隔：project,query,group,user,status,tracker,priority,activity,members-<项目id>")
    c2.add_argument("--if-stale", dest="if_stale", action="store_true",
                    help="只刷新已过期（>1h）的缓存，适合脚本定时跑")
    c2.set_defaults(func=cmd_cache)
    c3 = pcasub.add_parser("path", help="打印缓存目录")
    c3.set_defaults(func=cmd_cache)

    # ---------------- query：已存自定义 filter ----------------
    pq = sub.add_parser("query", help="已存查询（自定义 filter）：列出后可用 issue list --query 调用")
    pqsub = pq.add_subparsers(dest="query_cmd")
    q1 = pqsub.add_parser("list")
    q1.add_argument("--project", help="包含该项目可见的查询：id / identifier / 名称")
    q1.set_defaults(func=cmd_query_list)

    # ---------------- meta：枚举（建单/流转/报工要用到 id） ----------------
    p = sub.add_parser("meta", help="状态/跟踪器/优先级/活动 枚举")
    psub = p.add_subparsers(dest="meta_cmd")
    for kind in ("statuses", "trackers", "priorities", "activities"):
        mk = psub.add_parser(kind)
        mk.add_argument("--refresh", action="store_true",
                        help="刷新本地名称解析缓存（默认缓存 1 小时）")
        mk.set_defaults(func=cmd_meta, meta_kind=kind)
    mk = psub.add_parser("workflow", help="观测到的流转图（本地缓存，按跟踪器）")
    mk.add_argument("--tracker", help="只看某个跟踪器：id 或名称")
    mk.set_defaults(func=cmd_meta, meta_kind="workflow")
    mk = psub.add_parser("timezone", help="客户端/服务器时区与「服务器今天」口径")
    mk.set_defaults(func=cmd_meta, meta_kind="timezone")

    # ---------------- rules：企业必填规则（本地预校验） ----------------
    pu_ = sub.add_parser("rules", help="企业必填规则：查看/初始化/路径（改 rules.json 即生效）")
    rusub = pu_.add_subparsers(dest="rules_cmd")
    r1 = rusub.add_parser("show", help="当前生效的规则（未配置则说明不校验）")
    r1.set_defaults(func=cmd_rules)
    r2 = rusub.add_parser("init", help="写入本实例默认规则，并抓一份企业自定义信息快照")
    r2.add_argument("--force", action="store_true", help="覆盖已有 rules.json")
    r2.add_argument("--offline", action="store_true", help="只写规则，不抓企业信息快照")
    r2.add_argument("--no-personal", action="store_true", help="不创建个人层模板")
    r2.set_defaults(func=cmd_rules)
    r3 = rusub.add_parser("path", help="打印规则文件路径（企业/个人/快照）")
    r3.set_defaults(func=cmd_rules)
    r4 = rusub.add_parser("personal", help="写入个人规则模板 rules.personal.json（追加/覆盖企业层）")
    r4.add_argument("--force", action="store_true", help="覆盖已有个人规则")
    r4.set_defaults(func=cmd_rules)

    # ---------------- profile：企业自定义信息快照（7 天） ----------------
    pu2 = sub.add_parser("profile", help="企业自定义信息：状态/类型/活动/自定义字段/查询（7 天缓存）")
    prsub = pu2.add_subparsers(dest="profile_cmd")
    s1 = prsub.add_parser("show", help="快照摘要（默认不带全表）")
    s1.add_argument("--full", action="store_true", help="输出全量明细")
    s1.set_defaults(func=cmd_profile)
    s2 = prsub.add_parser("refresh", help="立即重抓（枚举/字段/查询）")
    s2.set_defaults(func=cmd_profile)
    s3 = prsub.add_parser("path", help="打印 profile.json 路径")
    s3.set_defaults(func=cmd_profile)

    # ---------------- raw：兜底 ----------------
    p = sub.add_parser("raw", help="任意端点兜底（删除类操作只能用这里）")
    p.add_argument("--method", default="GET")
    p.add_argument("--path", required=True)
    p.add_argument("--param", action="append", help="query 参数: k=v（可多次）")
    p.add_argument("--body-stdin", action="store_true", help="JSON body 从 stdin 读")
    p.add_argument("--max-bytes", dest="max_bytes", type=int, default=200000,
                   help="响应体积上限（默认 200KB；列表会按条截断并标 truncated，0 表示不限）")
    p.set_defaults(func=cmd_raw)

    return parser

def _add_time_filters(p):
    p.add_argument("--project", help="项目 id 或 identifier")
    p.add_argument("--issue", type=int)
    p.add_argument("--user", help="用户 id 或 me")
    p.add_argument("--from", dest="from_date", help="YYYY-MM-DD")
    p.add_argument("--to", dest="to_date", help="YYYY-MM-DD")
    p.add_argument("--spent-on", dest="spent_on", help="具体某天")
    p.add_argument("--limit", type=int, help="取前 N 条（默认 25）")
    p.add_argument("--all", action="store_true", help="翻页拉全量（务必配 --from/--to）")

def _add_issue_fields(p, create: bool):
    if create:
        p.add_argument("--subject")
        p.add_argument("--desc")
        p.add_argument("--desc-file")
        p.add_argument("--desc-stdin", action="store_true", help="描述从 stdin 读（长 PRD）")
        p.add_argument("--watcher-ids", type=lambda s: [int(x) for x in s.split(",")])
        p.add_argument("--is-private", action="store_true")
    p.add_argument("--project", help="项目 id / identifier / 名称")
    p.add_argument("--tracker", help="跟踪器 id 或名称（任务/缺陷/需求…）")
    p.add_argument("--priority", help="优先级 id 或名称（普通/高…）")
    p.add_argument("--category", type=int, help="分类 id")
    p.add_argument("--assignee", help="指派人：id / login / 姓名 / me")
    p.add_argument("--version", help="版本 id 或名称（需能确定项目）")
    p.add_argument("--parent", type=int)
    p.add_argument("--estimate", type=float)
    p.add_argument("--start-date", dest="start_date", help="开始日期 YYYY-MM-DD")
    p.add_argument("--due")
    p.add_argument("--status", help="状态 id 或名称（已解决/已关闭…）")
    p.add_argument("--progress", type=int)
    p.add_argument("--cf", action="append", help="自定义字段: <字段id>=<值>")
    p.add_argument("--note")
    p.add_argument("--private-note")

def main(argv=None) -> int:
    output.ensure_utf8_streams()
    try:
        localenv.apply()          # 本机数据目录：.local.env 补进环境变量
    except RedmineError as e:
        output.emit_error(e)
        return e.exit_code
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    try:
        g, rest = _extract_globals(list(argv))
        args = parser.parse_args(rest)
    except RedmineError as e:
        output.emit_error(e)
        return e.exit_code
    args.md = bool(g.get("--md"))
    args.json = bool(g.get("--json"))    # 兼容旧用法：默认就是 JSON，--json 仅强制覆盖 --md
    if args.json:
        args.md = False
    args.dry_run = bool(g.get("--dry-run"))
    args.yes = bool(g.get("--yes"))
    args.compact = bool(g.get("--compact"))
    args.quiet = bool(g.get("--quiet"))
    args.full = bool(g.get("--full"))
    args.brief = bool(g.get("--brief"))
    args.refresh = bool(g.get("--refresh"))
    resolvelib.set_refresh(args.refresh)
    args.fields = g.get("--fields")
    args.max_desc = int(g["--max-desc"]) if g.get("--max-desc") else 500
    args.timeout = int(g["--timeout"]) if g.get("--timeout") else None
    # 身份由调用方（agent）决定：只认 --profile / REDMINE_PROFILE，不替调用方存默认值
    args.profile = g.get("--profile")
    args.as_user = g.get("--as")
    # -o：统一格式开关（table|md / json / compact）
    fmt = (g.get("-o") or "").lower()
    if fmt in ("table", "md", "markdown"):
        args.md = True
    elif fmt == "json":
        args.md = False
    elif fmt == "compact":
        args.md = False
        args.compact = True
    elif fmt:
        output.emit_error(RedmineError(
            "BAD_OUTPUT_FORMAT", f"不支持的输出格式: {fmt}",
            hint="可用: -o json / -o table / -o compact（需要过滤再加 --jq）",
            exit_code=EXIT_USAGE))
        return EXIT_USAGE
    args.jq = g.get("--jq") or g.get("-q")
    if args.jq:
        args.md = False
        try:
            jqlib.compile_expr(args.jq)   # 发请求前先校验表达式
        except RedmineError as e:
            audit_call(args, None, "CMD", "jq", ok=False)
            output.emit_error(e)
            return e.exit_code
    if not getattr(args, "cmd", None):
        parser.print_help()
        return EXIT_USAGE
    args.rmx_cmd = args.cmd
    # 子命令名细化（config init 等）
    for attr in ("config_cmd", "project_cmd", "issue_cmd", "time_cmd",
                 "meta_cmd", "cert_cmd", "attachment_cmd", "wiki_cmd", "query_cmd", "cache_cmd"):
        if getattr(args, attr, None):
            args.rmx_cmd = f"{args.cmd} {getattr(args, attr)}"
    try:
        return args.func(args)
    except RedmineError as e:
        audit_call(args, None, "CMD", args.rmx_cmd, ok=False)
        output.emit_error(e)
        return e.exit_code
    except KeyboardInterrupt:
        return 130

if __name__ == "__main__":
    sys.exit(main())
