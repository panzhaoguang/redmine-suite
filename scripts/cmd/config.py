# -*- coding: utf-8 -*-
"""rmx cmd/config.py — 认证与证书：config / cert / mtls / setup / doctor。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import ssl
import subprocess
import sys
import urllib.request
import time
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import audit, config as cfglib, errors as errmod, jq as jqlib, num, output
from lib import profile as profilelib, rules as ruleslib, tz as tzlib
from lib import resolve as resolvelib
from lib.client import RedmineClient
from lib.errors import EXIT_CONFIRM, RedmineError
from lib.secrets import (backend_name, remove_credential, rename_credential,
                         save_credential)
from lib.cli import (
    EXIT_AUTH,
    EXIT_NET,
    EXIT_OK,
    EXIT_USAGE,
    audit_call,
    confirm_or_exit,
    emit,
    make_client,
    sanitize_api_key,
)

def cmd_config_init(args) -> int:
    args.profile = args.profile or "default"
    if not args.url:
        args.url = input("Redmine 地址（如 https://redmine.example.com）: ").strip()
    if not args.api_key_stdin:
        api_key = getpass.getpass("API Key（输入不回显，也可用 echo <key> | rmx config init --api-key-stdin）: ")
    else:
        api_key = sys.stdin.readline()
    api_key, key_info = sanitize_api_key(api_key)
    if not api_key:
        raise RedmineError("NO_API_KEY", "未提供 API Key",
                           hint="在 Redmine 「我的账号」页右侧获取；或用管道: echo <key> | rmx config init --api-key-stdin",
                           exit_code=EXIT_AUTH)
    if not args.url.startswith(("http://", "https://")):
        raise RedmineError("BAD_URL", f"url 缺少 http(s):// 前缀: {args.url}", exit_code=EXIT_USAGE)

    verify_tls = not args.no_verify_tls
    if args.no_verify_tls:
        if not args.yes:
            print(f"即将为 profile [{args.profile}] 关闭 TLS 校验（verify_tls=false），"
                  "存在中间人风险。确认请输入 yes:", file=sys.stderr)
            if input().strip().lower() != "yes":
                print("已取消。", file=sys.stderr)
                return EXIT_OK

    # 写非敏感项到 config.json
    data = cfglib._load_config_file()
    profiles = data.setdefault("profiles", {})
    prof = profiles.setdefault(args.profile, {})
    prof["url"] = args.url.rstrip("/")
    prof["verify_tls"] = verify_tls
    if args.ca_bundle:
        prof["ca_bundle"] = os.path.expanduser(args.ca_bundle)
    # mTLS 客户端证书（增量添加，不影响已有 url/key/verify_tls）
    cert_password = None
    if args.client_cert:
        cert_path = Path(os.path.expanduser(args.client_cert))
        if not cert_path.exists():
            raise RedmineError("CLIENT_CERT_NOT_FOUND",
                               f"客户端证书文件不存在: {args.client_cert}",
                               exit_code=EXIT_USAGE)
        key_path = None
        if args.client_key:
            key_path = Path(os.path.expanduser(args.client_key))
            if not key_path.exists():
                raise RedmineError("CLIENT_KEY_NOT_FOUND",
                                   f"客户端私钥文件不存在: {args.client_key}",
                                   exit_code=EXIT_USAGE)
        prof["client_cert"] = str(cert_path)
        if key_path:
            prof["client_key"] = str(key_path)
        if args.client_cert_pass_stdin:
            cert_password = sys.stdin.readline().strip() or None
    elif args.client_key:
        raise RedmineError("CLIENT_CERT_REQUIRED",
                           "--client-key 需与 --client-cert 同时提供", exit_code=EXIT_USAGE)
    cfglib.save_config_file(data)

    # 写 key 到保险箱（证书密码一并加密保存；密码只经 stdin，不进 argv/日志）
    backend = save_credential(args.profile, args.url.rstrip("/"), api_key,
                              client_cert_password=cert_password)

    result = {
        "profile": args.profile, "url": prof["url"],
        "credential_backend": backend,
        "verify_tls": verify_tls,
        "secrets_file": str(cfglib.profile_dir(args.profile) / cfglib.SECRETS_FILE),
        "note": "API Key 已加密保存；config show 只显示末 4 位。",
    }
    if key_info["removed_control_chars"]:
        result["key_sanitized"] = key_info
        result["key_note"] = (f"已从 API Key 中清除 {key_info['removed_control_chars']} 个控制字符"
                              "（常见于 bash read -s 输入时按了 Ctrl+V）；若非预期请重新输入。")
    if not key_info["is_40hex"]:
        result["key_format_warning"] = ("清洗后不是 40 位十六进制；Redmine 标准 API Key 为 "
                                        "40 位 hex，认证失败时请核对。")
    # 立即验证
    loaded = cfglib.load_profile(args.profile)
    if loaded["config"].get("api_key"):
        try:
            client = RedmineClient(loaded["config"])
            me = client.whoami()
            result["verified"] = True
            result["login"] = me.get("login")
            result["admin"] = bool(me.get("admin"))
        except RedmineError as e:
            result["verified"] = False
            result["verify_error"] = e.message
            result["verify_hint"] = e.hint
    emit(args, result)
    return EXIT_OK
def cmd_config_show(args) -> int:
    loaded = cfglib.load_profile(args.profile)
    cfg, sources = loaded["config"], loaded["sources"]
    key = cfg.get("api_key")
    masked = ("***" + key[-4:]) if key and len(key) >= 8 else None
    result = {
        "profile": cfg["profile"],
        "default_profile": cfglib.default_profile(),
        "display_name": cfg.get("display_name"),
        "site": {"slug": cfglib.site_slug_of(cfg["profile"]),
                 "name": cfglib.site_info(cfglib.site_slug_of(cfg["profile"])).get("name"),
                 "note": cfglib.site_info(cfglib.site_slug_of(cfg["profile"])).get("note")},
        "data_dir": str(cfglib.profile_dir(cfg["profile"])),
        "url": cfg.get("url"),
        "api_key": masked,
        "ca_bundle": cfg.get("ca_bundle"),
        "verify_tls": cfg.get("verify_tls"),
        "client_cert": cfg.get("client_cert"),
        "client_key": cfg.get("client_key"),
        "client_cert_password": ("***" if cfg.get("client_cert_password") else None),
        "default_project": cfg.get("default_project"),
        "server_tz": cfg.get("server_tz"),
        "sources": sources,
        "credential_backend": backend_name(),
        "home": str(cfglib.home_dir()),
    }
    if args.show_source is False:
        result.pop("sources")
    emit(args, result)
    return EXIT_OK
def cmd_config_test(args) -> int:
    client, cfg = make_client(args)
    t0 = time.time()
    try:
        me = client.whoami()
        audit_call(args, client, "GET", "/users/current.json", ok=True, t0=t0)
        emit(args, {"ok_auth": True, "login": me.get("login"),
                    "user_id": me.get("id"), "admin": bool(me.get("admin")),
                    "name": f"{me.get('firstname', '')} {me.get('lastname', '')}".strip()})
        return EXIT_OK
    except RedmineError as e:
        audit_call(args, client, "GET", "/users/current.json", ok=False, t0=t0, status=e.status)
        raise
def cmd_config_rm(args) -> int:
    existed_cfg = False
    data = cfglib._load_config_file()
    if args.profile in data.get("profiles", {}):
        del data["profiles"][args.profile]
        cfglib.save_config_file(data)
        existed_cfg = True
    existed_vault = remove_credential(args.profile)
    default_cleared = False
    if data.get("default_profile") == args.profile:
        data.pop("default_profile", None)
        cfglib.save_config_file(data)
        default_cleared = True
    emit(args, {"profile": args.profile,
                "config_removed": existed_cfg, "credential_removed": existed_vault,
                "default_profile_cleared": default_cleared})
    return EXIT_OK
def cmd_config_default(args) -> int:
    """看/设默认身份（写 config.json 的 default_profile，给程序读）。"""
    data = cfglib._load_config_file()
    known = cfglib.list_profiles()
    name = (getattr(args, "name", None) or "").strip()
    if getattr(args, "clear", False):
        data.pop("default_profile", None)
        cfglib.save_config_file(data)
        emit(args, {"default_profile": None, "cleared": True})
        return EXIT_OK
    if not name:
        emit(args, {"default_profile": data.get("default_profile"),
                    "resolved": cfglib.resolve_profile(args.profile),
                    "profiles": known})
        return EXIT_OK
    if name not in known:
        raise RedmineError("PROFILE_NOT_FOUND", f"身份不存在: {name}",
                           hint="现有身份：" + "、".join(known) + "；先 config init 新建",
                           exit_code=EXIT_USAGE)
    data["default_profile"] = name
    cfglib.save_config_file(data)
    audit.log("config default", "LOCAL", f"default_profile={name}", {},
              ok=True, profile=name)
    emit(args, {"default_profile": name, "resolved": cfglib.resolve_profile(None),
                "note": "这是全局默认，会影响所有调用方；会话内临时切人请用 "
                        "REDMINE_PROFILE=<身份> 而不是改这里"},
         {"default_profile": name,
          "scope": "global",
          "hint": "会话内切人用 REDMINE_PROFILE=<身份>"})
    return EXIT_OK


def cmd_config_rename(args) -> int:
    """重命名身份：改 config.json 键、搬用户目录、迁凭据、留审计。

    历史审计日志不改写（那段时间确实是旧名字在干活），只记一条 rename。
    """
    old = cfglib.resolve_profile(getattr(args, "old", None))
    new = (args.new or "").strip()
    if not new:
        raise RedmineError("BAD_ARGUMENTS", "新身份名不能为空", exit_code=EXIT_USAGE)
    if any(ch in new for ch in "/\\\0") or new in (".", ".."):
        raise RedmineError("BAD_PROFILE_NAME", f"身份名不能含路径分隔符: {new}",
                           hint="建议直接用 Redmine login，如 panzhaoguang", exit_code=EXIT_USAGE)
    if new == old:
        raise RedmineError("BAD_ARGUMENTS", "新旧身份名相同", exit_code=EXIT_USAGE)
    known = cfglib.list_profiles()
    if old not in known:
        raise RedmineError("PROFILE_NOT_FOUND", f"身份不存在: {old}",
                           hint="现有身份：" + "、".join(known) + "；用 --from <旧名> 指定",
                           exit_code=EXIT_USAGE)
    if new in known:
        raise RedmineError("PROFILE_EXISTS", f"身份已存在: {new}",
                           hint="换个名字，或先 config rm 掉旧的", exit_code=EXIT_USAGE)

    data = cfglib._load_config_file()
    profiles = data.setdefault("profiles", {})
    entry = profiles.pop(old, None) or {}

    # 凭据条目改名要在搬目录之前（条目键就是身份名）
    credential = rename_credential(old, new)
    dirs = [d for d in cfglib.candidate_dirs(old) if d.is_dir()]

    profiles[new] = entry
    if data.get("default_profile") == old:
        data["default_profile"] = new
    cfglib.save_config_file(data)

    dest = cfglib.profile_dir(new)
    moved = []
    for src in dirs:
        target = dest
        if src.name != old and src.parent.name == cfglib.USERS_DIR:  # 兼容旧一级布局
            target = cfglib.home_dir() / cfglib.USERS_DIR / new
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            shutil.move(str(src), str(target))
            moved.append(str(src))
    cfglib.ensure_layout(new)

    audit.log("config rename", "LOCAL", f"{old} -> {new}", {"moved": moved},
              ok=True, profile=new)
    emit(args, {"from": old, "to": new, "moved": moved,
                "credential_migrated": credential,
                "data_dir": str(dest),
                "note": "历史 audit.log 行里的 profile 字段仍是旧名，属正常"},
         {"credential_migrated": credential})
    return EXIT_OK


def cmd_profiles(args) -> int:
    known = cfglib.list_profiles()
    current = cfglib.resolve_profile(args.profile)
    data = {"profiles": known, "current": current if current in known else None,
            "default_profile": cfglib.default_profile()}
    if current not in known:
        data["hint"] = (f"当前解析到 [{current}]，但它未配置；"
                        "命令请显式带 --profile <身份>，或设 REDMINE_PROFILE")
    emit(args, data)
    return EXIT_OK
def cmd_config_update(args) -> int:
    """变更已有 profile 的地址 / Key / CA 证书 / TLS 开关，回车保持不变。"""
    loaded = cfglib.load_profile(args.profile)
    cfg = loaded["config"]
    profile = cfg["profile"]
    new_url, new_ca, ca_clear, new_vt, new_key = args.url, args.ca_bundle, args.ca_clear, args.verify_tls, None
    new_cc, new_ck, cc_clear = getattr(args, "client_cert", None), getattr(args, "client_key", None), getattr(args, "client_cert_clear", False)
    cc_password = ...   # 哨兵：未提供=保留旧值
    interactive = sys.stdin.isatty() and not any(
        [args.url, args.ca_bundle, args.ca_clear, args.verify_tls is not None, args.api_key_stdin,
         new_cc, new_ck, cc_clear, getattr(args, "client_cert_pass_stdin", False),
         getattr(args, "default_project", None), getattr(args, "clear_default_project", False),
         getattr(args, "display_name", None), getattr(args, "clear_display_name", False),
         getattr(args, "site_name", None), getattr(args, "site_note", None)])
    if interactive:
        print(f"== 变更配置（profile: {profile}，直接回车保持不变）==", file=sys.stderr)
        v = input(f"Redmine 地址（当前: {cfg.get('url')}）: ").strip()
        if v:
            new_url = v
        v = input(f"CA 证书路径（当前: {cfg.get('ca_bundle') or '无'}，输入 clear 清除）: ").strip()
        if v.lower() == "clear":
            ca_clear = True
        elif v:
            new_ca = v
        v = input(f"客户端证书 PEM（当前: {cfg.get('client_cert') or '无（mTLS 站点才需要）'}，输入 clear 清除）: ").strip()
        if v.lower() == "clear":
            cc_clear = True
        elif v:
            new_cc = v
        if new_cc:
            v = input("客户端私钥 PEM（证书已含私钥可回车跳过）: ").strip()
            if v:
                new_ck = v
        v = getpass.getpass("新 API Key（回车保持不变）: ")
        if v:
            new_key = v
        v = input(f"TLS 校验（当前: {cfg.get('verify_tls')}，回车保持 / yes / no）: ").strip().lower()
        if v == "yes":
            new_vt = True
        elif v == "no":
            new_vt = False
    key_info = None
    if args.api_key_stdin:
        new_key, key_info = sanitize_api_key(sys.stdin.readline())
        if not new_key:
            raise RedmineError("NO_API_KEY", "stdin 读入的 API Key 清洗后为空",
                               hint="重新输入；bash read -s 下不要按 Ctrl+V", exit_code=EXIT_AUTH)
    elif new_key:
        new_key, key_info = sanitize_api_key(new_key)
    if getattr(args, "client_cert_pass_stdin", False):
        cc_password = sys.stdin.readline().strip()  # 空串=清除已存密码

    data = cfglib._load_config_file()
    prof = data.setdefault("profiles", {}).setdefault(profile, {})
    changed: dict = {}
    if new_url:
        if not new_url.startswith(("http://", "https://")):
            raise RedmineError("BAD_URL", f"url 缺少 http(s):// 前缀: {new_url}", exit_code=EXIT_USAGE)
        prof["url"] = new_url.rstrip("/")
        changed["url"] = prof["url"]
    if ca_clear:
        prof.pop("ca_bundle", None)
        changed["ca_bundle"] = None
    elif new_ca:
        ca_path = Path(os.path.expanduser(new_ca))
        if not ca_path.exists():
            raise RedmineError("CA_NOT_FOUND", f"CA 证书文件不存在: {new_ca}", exit_code=EXIT_USAGE)
        prof["ca_bundle"] = str(ca_path)
        changed["ca_bundle"] = str(ca_path)
    if new_vt is False:
        prof["verify_tls"] = False
        changed["verify_tls"] = False
    elif new_vt is True:
        prof["verify_tls"] = True
        changed["verify_tls"] = True
    # 企业信息（config.json 的 sites.<slug>，换实例就是另一份）
    if getattr(args, "site_name", None) is not None or getattr(args, "site_note", None) is not None:
        slug = cfglib.site_slug_of(profile)
        if not slug:
            raise RedmineError("NO_URL", "尚未配置 Redmine 地址，算不出企业目录；先 config init --url",
                               exit_code=EXIT_USAGE)
        fields = {}
        if getattr(args, "site_name", None) is not None:
            fields["name"] = args.site_name.strip() or None
        if getattr(args, "site_note", None) is not None:
            fields["note"] = args.site_note.strip() or None
        # 直接改本函数手里的 data，别另开一次读改写（否则会被后面的 save 覆盖）
        sites = data.setdefault("sites", {})
        node = sites.setdefault(slug, {})
        for k, v in fields.items():
            if v is None:
                node.pop(k, None)
            else:
                node[k] = v
        if not node:
            sites.pop(slug, None)
        changed["site"] = {"slug": slug, **node}
    # 显示名（中文名），只影响输出
    if getattr(args, "clear_display_name", False):
        prof.pop("display_name", None)
        changed["display_name"] = None
    elif getattr(args, "display_name", None):
        prof["display_name"] = args.display_name.strip()
        changed["display_name"] = prof["display_name"]
    # 默认项目
    if getattr(args, "clear_default_project", False):
        prof.pop("default_project", None)
        changed["default_project"] = None
    elif getattr(args, "default_project", None):
        prof["default_project"] = args.default_project
        changed["default_project"] = args.default_project
    # 服务器时区（spent_on 的默认口径）
    if getattr(args, "clear_server_tz", False):
        prof.pop("server_tz", None)
        changed["server_tz"] = None
    elif getattr(args, "server_tz", None):
        off = tzlib.parse_offset(args.server_tz)
        if off is None:
            raise RedmineError("BAD_ARGUMENTS",
                               f"server_tz 无法解析: {args.server_tz}",
                               hint="示例：+08:00 / UTC+8 / 8 / -05:00", exit_code=EXIT_USAGE)
        prof["server_tz"] = tzlib.format_offset(off)
        changed["server_tz"] = prof["server_tz"]
        # Agent 侧缓存可接受天数（只影响提醒，不影响 rmx 取数）
    if getattr(args, "clear_agent_cache_days", False):
        nodefault = prof.pop("agent_cache_days", None)
        changed["agent_cache_days"] = None
        del nodefault
    elif getattr(args, "agent_cache_days", None) is not None:
        try:
            v = float(args.agent_cache_days)
        except (TypeError, ValueError):
            v = -1
        if v <= 0 or v > 365:
            raise RedmineError("BAD_ARGUMENTS",
                               f"--agent-cache-days 需在 1~365 之间，收到: {args.agent_cache_days}",
                               exit_code=EXIT_USAGE)
        prof["agent_cache_days"] = int(v) if v == int(v) else v
        changed["agent_cache_days"] = prof["agent_cache_days"]
# mTLS 客户端证书
    if cc_clear:
        prof.pop("client_cert", None)
        prof.pop("client_key", None)
        changed["client_cert"] = None
        changed["client_key"] = None
    elif new_cc:
        cc_path = Path(os.path.expanduser(new_cc))
        if not cc_path.exists():
            raise RedmineError("CLIENT_CERT_NOT_FOUND",
                               f"客户端证书文件不存在: {new_cc}", exit_code=EXIT_USAGE)
        prof["client_cert"] = str(cc_path)
        changed["client_cert"] = str(cc_path)
        if new_ck:
            ck_path = Path(os.path.expanduser(new_ck))
            if not ck_path.exists():
                raise RedmineError("CLIENT_KEY_NOT_FOUND",
                                   f"客户端私钥文件不存在: {new_ck}", exit_code=EXIT_USAGE)
            prof["client_key"] = str(ck_path)
            changed["client_key"] = str(ck_path)
        else:
            prof.pop("client_key", None)
            changed.pop("client_key", None)
    if new_key or cc_password is not ...:
        url_for_vault = prof.get("url") or cfg.get("url")
        if not url_for_vault:
            raise RedmineError("NO_URL", "尚未配置 Redmine 地址，先提供 --url", exit_code=EXIT_USAGE)
        key_for_vault = new_key or cfg.get("api_key")
        if not key_for_vault:
            raise RedmineError("NO_API_KEY", "尚无 API Key 可保存，先用 config init", exit_code=EXIT_AUTH)
        backend = save_credential(profile, url_for_vault, key_for_vault,
                                  client_cert_password=(cc_password if cc_password is not ...
                                                        else None))
        if new_key:
            changed["api_key"] = "***" + new_key[-4:]
            changed["credential_backend"] = backend
        if cc_password is not ...:
            changed["client_cert_password"] = "***" if cc_password else "(已清除)"
    if not changed:
        emit(args, {"changed": {}, "note": "无变更"})
        return EXIT_OK
    cfglib.save_config_file(data)

    result = {"profile": profile, "changed": changed}
    if key_info and key_info["removed_control_chars"]:
        result["key_sanitized"] = key_info
        result["key_note"] = (f"已从 API Key 中清除 {key_info['removed_control_chars']} 个控制字符"
                              "（常见于 bash read -s 输入时按了 Ctrl+V）。")
    if key_info and not key_info["is_40hex"]:
        result["key_format_warning"] = ("清洗后不是 40 位十六进制；Redmine 标准 API Key 为 "
                                        "40 位 hex，认证失败时请核对。")
    loaded2 = cfglib.load_profile(profile)
    if loaded2["config"].get("api_key") and loaded2["config"].get("url"):
        try:
            me = RedmineClient(loaded2["config"]).whoami()
            result.update({"verified": True, "login": me.get("login")})
        except RedmineError as e:
            result.update({"verified": False, "verify_error": e.message, "verify_hint": e.hint})
            if e.exit_code == EXIT_NET:
                result["fix"] = "疑似证书问题：确认 CA 证书为完整链（服务器证书→中间→根），或运行 config update --ca-bundle <路径>"
            elif e.code == "MTLS_CLIENT_CERT_REQUIRED":
                result["fix"] = "站点强制 mTLS：直接运行 rmx mtls <证书.p12> --yes（一步完成转换与挂载）"
    emit(args, result)
    return EXIT_OK
def _openssl_env() -> dict:
    """给 openssl 子进程补 legacy provider 路径（Git for Windows 的 openssl 3.x 需要）。

    用户不必再手工 `export OPENSSL_MODULES=/mingw64/lib/ossl-modules`。
    注意布局差异：PortableGit/Git for Windows 的 openssl.exe 在 usr/bin，
    legacy.dll 却在 mingw64/lib/ossl-modules，不能只用 exe 同级推导。
    """
    env = os.environ.copy()
    if env.get("OPENSSL_MODULES"):
        return env
    exe = shutil.which("openssl")
    candidates = []
    if exe:
        root = Path(exe).parent.parent.parent          # .../PortableGit/usr/bin/openssl.exe → .../PortableGit
        candidates += [
            root / "mingw64" / "lib" / "ossl-modules",  # Git for Windows / PortableGit
            Path(exe).parent.parent / "lib" / "ossl-modules",
            root / "usr" / "lib" / "ossl-modules",
        ]
    for c in candidates:
        if c.is_dir():
            env["OPENSSL_MODULES"] = str(c)
            return env
    # 兜底：MSYS 路径原生 Python 的 is_dir() 判不了，但 MSYS openssl 能自行解析
    if os.name == "nt" and exe and "git" in str(exe).lower():
        env["OPENSSL_MODULES"] = "/mingw64/lib/ossl-modules"
    return env
def convert_p12(p12: Path, out_path: Path, password_stdin: bytes | None = None,
                force_legacy: bool = False) -> dict:
    """p12/pfx → PEM（证书+私钥同文件），自动处理这类证书的两个固定坑。

    1. Git for Windows 的 openssl 3.x 需 OPENSSL_MODULES 才能加载 legacy provider；
    2. Windows 导出的 p12 常用 RC2-40 加密，openssl 3.x 默认报 unsupported，
       需追加 -legacy。先按常规试，命中特征再自动回退，无需用户判断或加参数。

    返回诊断 {"legacy": bool, "attempts": int, "modules_path": str|None}。
    """
    if not shutil.which("openssl"):
        raise RedmineError("OPENSSL_MISSING", "未找到 openssl 可执行文件",
                           hint="安装 OpenSSL（Git for Windows 自带 /usr/bin/openssl），"
                                "或手动转换后用 config update --client-cert 指向 PEM",
                           exit_code=EXIT_USAGE)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    env = _openssl_env()
    passin = ["-passin", "stdin"] if password_stdin is not None else ["-passin", "pass:"]
    base = ["openssl", "pkcs12", "-in", str(p12), "-nodes", *passin]
    attempts = [True] if force_legacy else [False, True]
    last_err = b""
    for i, legacy in enumerate(attempts, 1):
        cmd = base + (["-legacy"] if legacy else []) + ["-out", str(out_path)]
        try:
            proc = subprocess.run(cmd, input=password_stdin, env=env,
                                  capture_output=True, timeout=60)
        except Exception as e:
            raise RedmineError("OPENSSL_FAILED", f"调用 openssl 失败: {e}",
                               exit_code=EXIT_USAGE)
        if proc.returncode == 0:
            os.chmod(out_path, 0o600)
            return {"legacy": legacy, "attempts": i,
                    "modules_path": env.get("OPENSSL_MODULES")}
        last_err = proc.stderr or b""
        low = last_err.lower()
        # 密码错误不是算法问题，不回退 legacy，直接给可操作提示
        if (b"mac verify" in low or b"invalid password" in low
                or b"wrong password" in low):
            break
        if not (b"rc2" in low or b"unsupported" in low or b"legacy" in low
                or b"digital envelope" in low):
            break
    txt = last_err.decode("utf-8", "replace").strip()[:300]
    hint = "" if password_stdin is not None else "若 p12 有密码，用 --pass-stdin 从 stdin 传入。"
    raise RedmineError("P12_CONVERT_FAILED", f"p12 转 PEM 失败: {txt or 'openssl 返回非零'}",
                       hint=hint + "已自动尝试 -legacy；仍失败请确认 openssl 的 legacy provider 可用。",
                       exit_code=EXIT_USAGE)
def _pem_loadable(out_path: Path) -> tuple[bool, str]:
    try:
        ssl.create_default_context().load_cert_chain(certfile=str(out_path))
        return True, "证书链可被 Python ssl 加载"
    except ssl.SSLError as e:
        return False, f"PEM 已生成但 ssl 加载告警: {e}"
def cmd_cert_from_p12(args) -> int:
    """p12 → PEM 转换；RC2/3DES 老算法自动回退 -legacy，无需手工加参数。"""
    p12 = Path(os.path.expanduser(args.p12))
    if not p12.exists():
        raise RedmineError("P12_NOT_FOUND", f"p12 文件不存在: {args.p12}",
                           exit_code=EXIT_USAGE)
    out_path = (Path(os.path.expanduser(args.out))
                if args.out else cfglib.profile_site(cfglib.resolve_profile(args.profile))
                / cfglib.CERTS_DIR / "client.pem")
    password_stdin = None
    if args.pass_stdin:
        password_stdin = sys.stdin.readline().rstrip("\r\n").encode("utf-8") or b"\n"
    diag = convert_p12(p12, out_path, password_stdin=password_stdin,
                       force_legacy=args.legacy)
    loadable, detail = _pem_loadable(out_path)
    result = {
        "out": str(out_path),
        "chmod": "0600",
        "loadable_by_ssl": loadable,
        "legacy_used": diag["legacy"],
        "next_steps": [
            "一步到位可改用: rmx mtls <p12路径>（转换 + 挂载 + 验证）",
            f"手动挂载: rmx config update --client-cert {out_path} --yes",
            "然后 rmx doctor 验证 auth 恢复 200",
        ],
        "note": "私钥已 0600 保护；请勿将此 PEM 放入 skill 目录或提交到任何仓库。",
    }
    if not loadable:
        result["warning"] = detail + "（若为加密私钥，需再配置密码）"
    emit(args, result)
    return EXIT_OK
def cmd_mtls_setup(args) -> int:
    """一步完成 mTLS 客户端证书配置：p12 → PEM → 挂载到 profile → 验证。

    专用于「前置网关强制双向 TLS + 客户端证书以 p12/pfx 提供」这一类站点；
    普通单向 TLS 站点不需要本命令。RC2 老算法 p12 自动回退 -legacy。
    写操作走 dry-run → 确认(--yes) → 执行 三态门禁。
    """
    profile = args.profile or "default"
    p12 = Path(os.path.expanduser(args.p12))
    if not p12.exists():
        raise RedmineError("P12_NOT_FOUND", f"p12 文件不存在: {args.p12}",
                           exit_code=EXIT_USAGE)
    out_path = (Path(os.path.expanduser(args.out))
                if args.out else cfglib.profile_site(cfglib.resolve_profile(args.profile))
                / cfglib.CERTS_DIR / "client.pem")
    if getattr(args, "dry_run", False):
        emit(args, {"dry_run": True, "plan": {
            "profile": profile, "p12": str(p12), "pem": str(out_path),
            "steps": ["转换 p12 → PEM（自动识别 RC2 老算法）",
                      "写入 profile 的 client_cert", "用现有 URL/Key 做一次认证验证"]},
            "note": "预览模式：未写 PEM、未修改配置。"})
        return EXIT_OK
    password_stdin = None
    if args.pass_stdin:
        password_stdin = sys.stdin.readline().rstrip("\r\n").encode("utf-8") or b"\n"
    confirm_or_exit(args, f"mtls: 把 {p12.name} 转为 PEM 并挂载到 profile [{profile}]")
    diag = convert_p12(p12, out_path, password_stdin=password_stdin)
    loadable, _detail = _pem_loadable(out_path)

    data = cfglib._load_config_file()
    prof = data.setdefault("profiles", {}).setdefault(profile, {})
    prof["client_cert"] = str(out_path)
    cfglib.save_config_file(data)

    verified: dict = {"skipped": "尚未配置 URL 或 API Key，先跑 rmx setup / config init"}
    loaded = cfglib.load_profile(profile)
    if loaded["config"].get("url") and loaded["config"].get("api_key"):
        try:
            me = RedmineClient(loaded["config"]).whoami()
            verified = {"ok": True, "login": me.get("login")}
        except RedmineError as e:
            verified = {"ok": False, "error": e.message, "hint": e.hint}
    emit(args, {
        "profile": profile, "pem": str(out_path), "chmod": "0600",
        "legacy_used": diag["legacy"], "loadable_by_ssl": loadable,
        "attached": True, "verified": verified,
        "next_steps": ["rmx doctor", "rmx me"],
        "note": "私钥仅存于用户数据目录（0600），不进 skill 目录 / 审计 / 聊天。",
    })
    return EXIT_OK
def cmd_setup(args) -> int:
    """首次使用引导：地址 → CA 证书 → API Key → 常用项目。已配置则提示变更方式。"""
    profile = args.profile or os.environ.get("REDMINE_PROFILE") or "default"
    loaded = cfglib.load_profile(profile)
    cfg = loaded["config"]
    if cfg.get("url") and cfg.get("api_key") and not args.force:
        emit(args, {"status": "already_configured", "profile": profile,
                    "url": cfg.get("url"),
                    "hint": "变更地址/Key/证书用: rmx config update；重新引导: rmx setup --force"})
        return EXIT_OK
    if args.non_interactive or not sys.stdin.isatty():
        emit(args, {"status": "needs_config", "profile": profile,
                    "agent_guide": {
                        "collect": [
                            {"field": "url", "ask": "Redmine 地址（如 https://redmine.example.com）", "required": True},
                            {"field": "api_key", "ask": "API Key（「我的账号」页右侧；只走 stdin/getpass，不进命令行/聊天记录）", "required": True},
                            {"field": "p12", "ask": "p12/pfx 路径（仅站点强制 mTLS 时；一条命令即可: rmx mtls <路径> --yes）", "required": False},
                        ],
                        "write_cmd": "echo <API_KEY> | {py} {script} config init --url <地址> --api-key-stdin",
                        "mtls_cmd": "{py} {script} mtls <p12路径> --yes",
                        "verify": ["{py} {script} doctor", "{py} {script} me"],
                        "key_hint": "bash read -s 输入时不要按 Ctrl+V（会混入 0x16 导致 nginx 400）；程序会自动清洗并提示。",
                    },
                    "steps": [
                        "echo <你的APIKey> | py -3 scripts/rmx.py config init --url https://<Redmine地址> --api-key-stdin",
                        "仅 mTLS 站点追加: rmx mtls <user.p12> --yes（自动识别 RC2 老算法、转换并挂载）",
                        "rmx doctor 自检 → rmx me 确认身份",
                    ]})
        return EXIT_OK

    print(f"== Redmine Suite 首次配置（profile: {profile}）==", file=sys.stderr)
    url = input("1/3 Redmine 地址（如 https://redmine.example.com）: ").strip()
    if not url.startswith(("http://", "https://")):
        raise RedmineError("BAD_URL", f"url 缺少 http(s):// 前缀: {url}", exit_code=EXIT_USAGE)
    ca_bundle = None
    if args.ca_bundle:
        ca_bundle = args.ca_bundle
    elif url.startswith("https://"):
        v = input("1/3 自签/企业 CA 证书路径（没有直接回车）: ").strip()
        if v:
            ca_bundle = os.path.expanduser(v)
    api_key = getpass.getpass("2/3 API Key（输入不回显，在 Redmine「我的账号」页右侧获取）: ").strip()
    if not api_key:
        raise RedmineError("NO_API_KEY", "未提供 API Key",
                           hint="也可走管道: echo <key> | rmx config init --api-key-stdin",
                           exit_code=EXIT_AUTH)
    data = cfglib._load_config_file()
    prof = data.setdefault("profiles", {}).setdefault(profile, {})
    prof["url"] = url.rstrip("/")
    prof["verify_tls"] = True
    if ca_bundle:
        prof["ca_bundle"] = ca_bundle
    cfglib.save_config_file(data)
    backend = save_credential(profile, url.rstrip("/"), api_key)

    result: dict = {"profile": profile, "url": prof["url"], "credential_backend": backend}
    try:
        loaded2 = cfglib.load_profile(profile)
        client = RedmineClient(loaded2["config"])
        me = client.whoami()
        result.update({"verified": True, "login": me.get("login"), "admin": bool(me.get("admin"))})
        result["next"] = "rmx doctor 自检；日后变更配置用 rmx config update"
    except RedmineError as e:
        result.update({"verified": False, "verify_error": e.message})
        if e.exit_code == EXIT_NET:
            result["fix"] = ("证书校验失败：向管理员索取 CA 证书（完整链 PEM），"
                             "然后运行 rmx config update --ca-bundle <路径>")
        else:
            result["verify_hint"] = e.hint
    emit(args, result)
    return EXIT_OK
def cmd_doctor(args) -> int:
    checks: list[dict] = []

    def add(name, status, detail, hint=None):
        checks.append({"name": name, "status": status, "detail": detail,
                       **({"hint": hint} if hint else {})})

    # 0. 解释器与终端编码（换机器第一现场）
    ver = sys.version_info
    min_ok = (ver.major, ver.minor) >= (3, 8)
    enc = (getattr(sys.stdout, "encoding", "") or "").lower().replace("-", "")
    add("python",
        "pass" if (min_ok and enc == "utf8") else ("fail" if not min_ok else "warn"),
        f"Python {ver.major}.{ver.minor}.{ver.micro}，stdout 编码 {enc or 'unknown'}",
        None if (min_ok and enc == "utf8") else (
            f"需要 Python 3.8+（当前 {ver.major}.{ver.minor}）" if not min_ok
            else "stdout 非 UTF-8，已在输出层自动切 UTF-8（errors=replace）；Windows 建议用 Windows Terminal"))

    loaded = cfglib.load_profile(args.profile)
    cfg, sources = loaded["config"], loaded["sources"]

    # 1. config
    problems = cfglib.validate_profile(cfg, need_key=False)
    add("config", "pass" if not problems else "fail",
        "；".join(problems) if problems else f"profile={cfg['profile']} url={cfg.get('url')}",
        "运行 rmx config init" if problems else None)

    # 2. backend / 解密
    backend = backend_name()
    if cfg.get("api_key"):
        add("credential", "pass", f"后端={backend}，解密成功（key 末4位 ***{cfg['api_key'][-4:]}）")
    else:
        add("credential", "fail", f"后端={backend}，未取得 API Key", "设置 REDMINE_API_KEY 或 config init")

    client = None
    if cfg.get("url") and cfg.get("api_key"):
        client = RedmineClient(cfg)

    # 3. DNS
    if client:
        import urllib.parse
        host = urllib.parse.urlsplit(client.base_url).hostname
        try:
            infos = socket_getaddrinfo(host)
            add("dns", "pass", f"{host} -> {infos[0][4][0]}")
        except Exception as e:
            add("dns", "fail", f"{host} 解析失败: {e}", "检查网络或 hosts")
            host = None

    # 4. TLS 裸握手
    if client and client.base_url.startswith("https://") and host:
        tls_detail = raw_tls_check(client.base_url, client._ssl_context())
        add("tls", tls_detail[0], tls_detail[1], tls_detail[2])

    # 4b. mTLS 客户端证书
    if cfg.get("client_cert"):
        cc_path = Path(os.path.expanduser(str(cfg["client_cert"])))
        if not cc_path.exists() or not os.access(cc_path, os.R_OK):
            add("client_cert", "fail", f"客户端证书不可读: {cc_path}",
                "检查文件路径与权限；用 rmx config update --client-cert 修正")
        else:
            try:
                probe = ssl.create_default_context()
                probe.load_cert_chain(
                    certfile=str(cc_path),
                    keyfile=(os.path.expanduser(str(cfg["client_key"]))
                             if cfg.get("client_key") else None),
                    password=(lambda: cfg.get("client_cert_password"))
                    if cfg.get("client_cert_password") else None)
                add("client_cert", "pass",
                    f"客户端证书已配置并可加载: {cc_path}"
                    + ("（含加密私钥，密码已存保险箱）" if cfg.get("client_cert_password") else "（私钥未加密）"))
            except (ssl.SSLError, OSError) as e:
                add("client_cert", "fail", f"客户端证书加载失败: {e}",
                    "PEM 须含证书与 PRIVATE KEY（PKCS#8/RSA）。p12 请先用 rmx cert from-p12 转换；"
                    "加密私钥需配置密码: config update --client-cert-pass-stdin")
    else:
        add("client_cert", "warn", "未配置客户端证书（单向 TLS 站点可忽略）")

    # 4c. openssl（仅 p12 转换与 mtls 一键配置需要）
    exe = shutil.which("openssl")
    add("openssl", "pass" if exe else "warn",
        f"openssl={exe}" if exe else "未找到 openssl：p12 转换与 mtls 一键配置不可用，其余功能不受影响",
        None if exe else "macOS: brew install openssl；Windows: 随 Git for Windows 提供，或装 OpenSSL")

    # 4c2. 企业必填规则（本地预校验）
    try:
        rl = ruleslib.load()
    except ValueError as e:
        add("rules", "fail", str(e), f"修好 {ruleslib.path()} 或删除该文件关闭预校验")
    else:
        if rl is None:
            add("rules", "warn", "未配置 rules.json，不做本地必填预校验",
                "本实例规则固定就执行一次 rmx rules init（工时需 issue+备注、已排期需起止日期、已解决需评分+审核人）")
        else:
            tl = (rl.get("time_log") or {}).get("require") or []
            tr = list((rl.get("transitions") or {}).keys())
            layers = rl.get("_layers") or {}
            tag = "企业层" + ("+个人层" if layers.get("personal") else "")
            issues = []
            if client:
                try:
                    issues = ruleslib.validate_against_cache(
                        rl, resolvelib.enum_items(client, "status"),
                        resolvelib.enum_items(client, "tracker"),
                        resolvelib.enum_items(client, "custom_field"))
                except Exception:
                    issues = []
            add("rules", "warn" if issues else "pass",
                f"已配置（{tag}）：工时必填 {','.join(tl) or '无'}；流转约束 {','.join(tr) or '无'}"
                + (f"；{len(issues)} 条规则引用的对象已不存在" if issues else ""),
                "；".join(i["message"] for i in issues[:3]) if issues else None)

    # 4c3. 企业自定义信息缓存（rmx 1 小时重取 / Agent 可读 7 天）
    ps = profilelib.status(client)
    if not ps.get("configured"):
        add("profile", "warn", "企业自定义信息缓存不全（状态/类型/活动/字段/查询）",
            "执行一次 rmx profile refresh，之后 Agent 直接 Read cache 目录，不必反复请求")
    elif ps.get("stale"):
        add("profile", "warn",
            f"缓存最旧一份 {ps.get('oldest_days')} 天（Agent 阈值 {ps.get('agent_ttl_days')} 天）",
            "rmx profile refresh")
    else:
        c = ps.get("counts") or {}
        add("profile", "pass",
            f"最旧 {ps.get('oldest_days')} 天：状态 {c.get('status')} / 类型 {c.get('tracker')} / "
            f"活动 {c.get('activity')} / 字段 {c.get('custom_field')} / 查询 {c.get('query')}"
            f"（rmx 每 {ps.get('command_ttl_min')} 分钟重取）")

    # 4d. 时区口径：spent_on 用服务器日期，客户端与服务器跨日时会算错一天
    tzs = tzlib.status(cfg)
    if not tzs["offset_configured"]:
        add("timezone", "warn",
            f"客户端 {tzs['client']['offset']}，服务器时区未记录；查重退回本地日期 {tzs['client']['today']}",
            "确认一次服务器时区后固定下来：rmx config update --server-tz +08:00")
    else:
        same = tzs["same_day"]
        add("timezone", "pass" if same else "warn",
            f"客户端 {tzs['client']['offset']} / 服务器 {tzs['server']['offset']}"
            f"（{tzs['server']['source']}），今天 "
            f"{'一致 ' + tzs['client']['today'] if same else tzs['client']['today'] + ' vs ' + tzs['server']['today']}",
            None if same else "两边日期不同：涉及 spent_on 的写入请显式带 --spent-on，避免算到别的天")

    # 5. auth
    if client:
        try:
            me = client.whoami()
            add("auth", "pass", f"login={me.get('login')} id={me.get('id')} admin={bool(me.get('admin'))}")
        except RedmineError as e:
            add("auth", "fail", e.message, e.hint)
            me = {}
        # 6. permission
        try:
            perm = client.probe_users_permission()
            if perm == "admin":
                add("permission", "pass", "/users.json 可访问（管理员），users/roles/groups 全量可用")
            else:
                add("permission", "warn",
                    "/users.json 403（非管理员）——套件自动降级到 memberships.json，用户级统计可能不完整")
        except RedmineError as e:
            add("permission", "fail", f"/users.json 探测异常: {e.message}")
        # 7. api.enabled（401 vs 403 已在 auth 区分）
        if "auth" in [c["name"] for c in checks]:
            auth_status = next(c for c in checks if c["name"] == "auth")
            if auth_status["status"] == "fail" and auth_status["detail"].startswith("HTTP 406"):
                add("api_enabled", "fail", "Redmine 未启用 REST API",
                    "管理员在「管理→配置→API」勾选『启用 REST web service』")
            else:
                add("api_enabled", "pass", "REST API 响应正常")
        # 8. version
        ver = client.detect_version()
        if ver:
            add("version", "pass", f"Redmine {ver}")
        else:
            add("version", "info",
                "API 未暴露版本（/admin/info.json 与 / 均 403，Redmine 无版本端点），按 6.x 语法工作")
        # 9. clock
        drift = clock_drift(client)
        if drift is None:
            add("clock", "info", "取不到服务器 Date 头，跳过时间偏差检查（报工日期仍以服务端回填为准）")
        elif abs(drift) > 300:
            add("clock", "warn", f"本机与服务器时间偏差 {drift:+d} 秒（>5 分钟）",
                "校准系统时间，否则时间过滤/证书有效期判断可能异常")
        else:
            add("clock", "pass", f"时间偏差 {drift:+d} 秒")
        # 10. proxy
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        tls_ok = any(c["name"] == "tls" and c["status"] == "pass" for c in checks)
        if proxy and tls_ok:
            # 平台/公司注入的代理，TLS 已验通就没必要每次提醒
            add("proxy", "pass", "环境已设 HTTPS_PROXY，TLS 校验已通过（无需额外配置）")
        elif proxy:
            add("proxy", "warn", "检测到 HTTPS_PROXY 且 TLS 未验通；若代理重签证书，需把公司根 CA 加入 ca_bundle")
        else:
            add("proxy", "pass", "未检测到 HTTPS 代理")
    # 11. verify_tls 声明（仅 https 才有意义）
    if (cfg.get("url") or "").startswith("https://") and cfg.get("verify_tls") is False:
        add("tls_verify", "fail", "verify_tls=false（TLS 校验关闭）",
            "重新运行 config init 恢复校验，或配置正确的 ca_bundle")

    counts = {s: sum(1 for c in checks if c["status"] == s)
              for s in ("pass", "warn", "fail", "info")}
    emit(args, {"profile": cfg["profile"], "checks": checks, "summary": counts})
    return EXIT_OK  # 健康度通过 checks[].status 表达
def socket_getaddrinfo(host):
    import socket
    return socket.getaddrinfo(host, 443)
def raw_tls_check(base_url: str, ctx) -> tuple[str, str, str | None]:
    try:
        import socket as _s
        import urllib.parse
        parts = urllib.parse.urlsplit(base_url)
        host, port = parts.hostname, parts.port or 443
        with _s.create_connection((host, port), timeout=10) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
        not_after = cert.get("notAfter")
        san = cert.get("subjectAltName", [])
        san_names = [v for k, v in san if k == "DNS"][:3]
        detail = f"证书链验证通过; notAfter={not_after}; SAN={san_names or '(无 DNS SAN，若用 IP 访问需确认 IP SAN)'}"
        return "pass", detail, None
    except ssl.SSLCertVerificationError as e:
        return ("fail", f"证书校验失败: {e.verify_message or e}",
                "常见原因：自签证书未配置 ca_bundle；证书链缺中间证书；CN/SAN 与域名不符；公司代理 MITM。见 references/ca-and-tls.md")
    except Exception as e:
        return "fail", f"TLS 握手失败: {e}", "检查端口/防火墙/proxy"
def clock_drift(client: RedmineClient) -> int | None:
    """读服务器 Date 头算偏差。先 HEAD 根路径，失败再打一个轻量 API 端点。

    根路径可能被网关 403（只放行 /redmine/*.json），所以必须有 API 兜底，
    否则永远拿不到 Date 头、体检一直 warn。
    """
    from email.utils import parsedate_to_datetime
    from datetime import timezone
    headers = {"X-Redmine-API-Key": getattr(client, "api_key", "") or ""}
    targets = [client.base_url, client.base_url + "/issue_statuses.json"]
    for url in targets:
        for method in ("HEAD", "GET"):
            try:
                req = urllib.request.Request(url, method=method, headers=headers)
                with urllib.request.urlopen(req, timeout=10,
                                            context=client._ssl_context()) as r:
                    date_hdr = r.headers.get("Date")
                if not date_hdr:
                    continue
                server = parsedate_to_datetime(date_hdr)
                if server.tzinfo is None:
                    server = server.replace(tzinfo=timezone.utc)
                return int(server.timestamp() - time.time())
            except Exception:
                continue
    return None

