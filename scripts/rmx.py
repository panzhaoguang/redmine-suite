#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rmx — Redmine 套件统一 CLI 入口。

用法: scripts/rmx <command> ... [--md|--json] [--compact] [--profile NAME] [--dry-run] [--yes]

范围: 认证与证书（config/cert/mtls/setup/doctor）、项目查询、问题查改建与流转、
      耗时查与记、meta 枚举、raw 兜底。

输出契约:
  成功 {"ok": true, "data": ..., "meta": {...}}
  失败 {"ok": false, "error": {"code","message","status","hint","errors"}}（stderr）

代码章节索引（便于改）:
  helpers → config/cert/mtls/setup/doctor → me/project → issue → time
  → meta/raw → emit/parser/main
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
import time
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import audit, config as cfglib, errors as errmod, jq as jqlib, num, output
from lib import resolve as resolvelib
from lib.client import RedmineClient
from lib.errors import EXIT_CONFIRM, RedmineError
from lib.secrets import backend_name, remove_credential, save_credential

EXIT_USAGE = errmod.EXIT_USAGE
EXIT_AUTH = errmod.EXIT_AUTH
EXIT_NET = errmod.EXIT_NET
EXIT_OK = errmod.EXIT_OK


# ================================================================ helpers

def sanitize_api_key(raw: str) -> tuple[str, dict]:
    """清洗从 stdin/getpass 读入的 API Key，返回 (清洗结果, 诊断信息)。

    只处理「输入渠道混入控制字符」这一类坏法：Windows/Git Bash 下用
    `read -s` 输入时按 Ctrl+V 会混入 0x16(SYN)，nginx 会直接返回 400
    且响应体为空，错误信息里完全看不出是 Key 的问题。控制字符不可能属于
    合法 API Key，可安全剔除；但剔除结果必须回显，绝不静默改写。
    """
    stripped = (raw or "").strip()
    cleaned = "".join(ch for ch in stripped if ord(ch) >= 32 and ord(ch) != 127)
    info = {
        "removed_control_chars": len(stripped) - len(cleaned),
        "length_before": len(stripped),
        "length_after": len(cleaned),
        "is_40hex": (len(cleaned) == 40 and
                     all(c in "0123456789abcdefABCDEF" for c in cleaned)),
    }
    return cleaned, info


def make_client(args) -> tuple[RedmineClient, dict]:
    """从 args 取 profile，构造客户端。配置缺失抛 RedmineError。"""
    loaded = cfglib.load_profile(getattr(args, "profile", None))
    cfg = loaded["config"]
    problems = cfglib.validate_profile(cfg, need_key=True)
    if problems:
        raise RedmineError("CONFIG_INCOMPLETE", "；".join(problems),
                           hint="首次使用运行: rmx setup（交互式引导）；或 rmx config init / 设置 REDMINE_URL / REDMINE_API_KEY",
                           exit_code=EXIT_AUTH)
    client = RedmineClient(cfg)
    timeout = getattr(args, "timeout", None)
    if timeout:
        client.timeout = timeout
    switch = getattr(args, "as_user", None)
    if switch:
        client.set_switch_user(switch)
    return client, cfg


def warn_switch_user(client: RedmineClient, args) -> None:
    """--as 只对管理员生效（普通账号被静默忽略），必须明确告知，不能假装成功。"""
    if not getattr(args, "as_user", None):
        return
    me = client.whoami()
    if not me.get("admin"):
        output.warn("--as 代查仅管理员账号生效；当前账号非管理员，"
                    f"X-Redmine-Switch-User 将被服务端忽略，返回的仍是自己的数据（as={args.as_user}）")


def confirm_or_exit(args, summary: str) -> None:
    """写操作三态门禁：dry-run / TTY 确认 / 非 TTY 无 --yes 退 10。"""
    if getattr(args, "dry_run", False):
        return  # 调用方已打印 payload
    if getattr(args, "yes", False):
        return
    if sys.stdin.isatty():
        try:
            ans = input(f"确认执行? [{summary}] 输入 yes 继续: ")
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if ans.strip().lower() == "yes":
            return
        print("已取消。", file=sys.stderr)
        sys.exit(EXIT_OK)
    raise RedmineError(
        "CONFIRM_REQUIRED",
        f"非交互环境执行写操作需要 --yes。将执行: {summary}",
        hint="确认无误后加 --yes 重跑；先加 --dry-run 预览 payload。",
        exit_code=EXIT_CONFIRM)


def audit_call(args, client: RedmineClient | None, method, path, params=None,
               ok=True, t0=None, dry_run=False, status=None):
    dt = int((time.time() - t0) * 1000) if t0 else 0
    key = getattr(client, "api_key", None) if client else os.environ.get("REDMINE_API_KEY")
    audit.log(cmd=args.__dict__.get("rmx_cmd", "unknown"), method=method, path=path,
              params=params, ok=ok, duration_ms=dt, dry_run=dry_run,
              api_key=key, status=status)


def normalize_args(args, client, project_id=None) -> None:
    """把名称类参数就地换成 id：--tracker 任务 / --status 已解决 / --priority 高 /
    --activity 开发 / --assignee 张三 / --version v1.0.0。数字原样通过。

    解析失败会抛 RedmineError（带可选值清单），不会静默传个错 id 给服务端。
    """
    for attr, kind in (("tracker", "tracker"), ("priority", "priority"),
                       ("status", "status"), ("activity", "activity")):
        val = getattr(args, attr, None)
        if val is None or val == "":
            continue
        if attr == "status" and str(val) in ("open", "closed", "*"):
            continue  # 过滤器语义，交给 API
        setattr(args, attr, resolvelib.resolve_enum(client, kind, val))
    if getattr(args, "assignee", None) not in (None, ""):
        args.assignee = resolvelib.resolve_user(client, args.assignee, project_id)
    if getattr(args, "user", None) not in (None, ""):
        args.user = resolvelib.resolve_user(client, args.user, project_id)
    if getattr(args, "version", None) not in (None, ""):
        args.version = resolvelib.resolve_version(client, project_id, args.version)


def default_project_of(cfg) -> str | None:
    val = (cfg or {}).get("default_project")
    return str(val) if val not in (None, "") else None


def meta_with_warnings(meta: dict | None, warnings: list[str]) -> dict:
    m = dict(meta or {})
    if warnings:
        m["warnings"] = warnings
    return m


# ================================================================ config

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
        "secrets_file": str(cfglib.home_dir() / cfglib.SECRETS_FILE),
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
        "url": cfg.get("url"),
        "api_key": masked,
        "ca_bundle": cfg.get("ca_bundle"),
        "verify_tls": cfg.get("verify_tls"),
        "client_cert": cfg.get("client_cert"),
        "client_key": cfg.get("client_key"),
        "client_cert_password": ("***" if cfg.get("client_cert_password") else None),
        "default_project": cfg.get("default_project"),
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
    emit(args, {"profile": args.profile,
                "config_removed": existed_cfg, "credential_removed": existed_vault})
    return EXIT_OK


def cmd_profiles(args) -> int:
    emit(args, {"profiles": cfglib.list_profiles(), "current": args.profile or "default"})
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
         getattr(args, "default_project", None), getattr(args, "clear_default_project", False)])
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
    # 默认项目
    if getattr(args, "clear_default_project", False):
        prof.pop("default_project", None)
        changed["default_project"] = None
    elif getattr(args, "default_project", None):
        prof["default_project"] = args.default_project
        changed["default_project"] = args.default_project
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


# ================================================================ cert（客户端证书辅助，mTLS）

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
                if args.out else cfglib.ensure_dirs() / "certs" / "client.pem")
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
                if args.out else cfglib.ensure_dirs() / "certs" / "client.pem")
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


# ================================================================ 首次引导 setup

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


# ================================================================ doctor

def cmd_doctor(args) -> int:
    checks: list[dict] = []

    def add(name, status, detail, hint=None):
        checks.append({"name": name, "status": status, "detail": detail,
                       **({"hint": hint} if hint else {})})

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
            add("version", "warn", "无法探测版本（按 6.x 语法工作，未硬校验）")
        # 9. clock
        drift = clock_drift(client)
        if drift is None:
            add("clock", "warn", "无法获取服务器时间（Date 头）")
        elif abs(drift) > 300:
            add("clock", "warn", f"本机与服务器时间偏差 {drift:+d} 秒（>5 分钟）",
                "校准系统时间，否则时间过滤/证书有效期判断可能异常")
        else:
            add("clock", "pass", f"时间偏差 {drift:+d} 秒")
        # 10. proxy
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if proxy:
            add("proxy", "warn", f"检测到 HTTPS_PROXY={proxy}。若代理重签证书，需把公司根 CA 加入 ca_bundle")
        else:
            add("proxy", "pass", "未检测到 HTTPS 代理")
    # 11. verify_tls 声明（仅 https 才有意义）
    if (cfg.get("url") or "").startswith("https://") and cfg.get("verify_tls") is False:
        add("tls_verify", "fail", "verify_tls=false（TLS 校验关闭）",
            "重新运行 config init 恢复校验，或配置正确的 ca_bundle")

    counts = {s: sum(1 for c in checks if c["status"] == s) for s in ("pass", "warn", "fail")}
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
    try:
        url = client.base_url
        req = urllib_request_head(url)
        with urllib.request.urlopen(req, timeout=10, context=client._ssl_context()) as r:
            date_hdr = r.headers.get("Date")
        if not date_hdr:
            return None
        from email.utils import parsedate_to_datetime
        from datetime import timezone
        server = parsedate_to_datetime(date_hdr)
        if server.tzinfo is None:
            server = server.replace(tzinfo=timezone.utc)
        return int((server - time.time.__self__ if False else 0) or (server.timestamp() - time.time()))
    except Exception:
        return None


def urllib_request_head(url):
    return urllib.request.Request(url, method="GET")


# ================================================================ me / project

def cmd_me(args) -> int:
    """当前身份。默认只回摘要：管理员身份下的 /users/current.json 会带回 api_key
    与全部 memberships，整包打印既费 token 又是凭据泄露面（输出层另有脱敏兜底）。"""
    client, cfg = make_client(args)
    t0 = time.time()
    me = client.whoami()
    audit_call(args, client, "GET", "/users/current.json", t0=t0)
    if getattr(args, "full", False):
        emit(args, me)
        return EXIT_OK
    memberships = me.get("memberships") or []
    emit(args, {
        "id": me.get("id"),
        "login": me.get("login"),
        "name": f"{me.get('lastname') or ''}{me.get('firstname') or ''}".strip() or None,
        "mail": me.get("mail"),
        "admin": bool(me.get("admin")),
        "status": me.get("status"),
        "memberships": len(memberships),
    })
    return EXIT_OK


def _bookmarks_path() -> Path:
    d = Path(os.environ.get("REDMINE_SUITE_HOME") or (Path.home() / ".redmine-suite"))
    d.mkdir(parents=True, exist_ok=True)
    return d / "bookmarks.json"


def _load_bookmarks() -> dict:
    try:
        return json.loads(_bookmarks_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_bookmarks(data: dict) -> None:
    _bookmarks_path().write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                 encoding="utf-8")


def bookmarked_ids(client) -> list:
    return [int(x) for x in _load_bookmarks().get(getattr(client, "base_url", ""), [])]


def cmd_project_bookmark(args) -> int:
    """本地书签（Redmine 自己的书签存在用户偏好里，没有 API，这里单独维护一份）。"""
    client, cfg = make_client(args)
    key = getattr(client, "base_url", "")
    store = _load_bookmarks()
    ids = [int(x) for x in store.get(key, [])]
    if args.bookmark_cmd == "list":
        names = {p.get("id"): p.get("name") for p in resolvelib.project_items(client)}
        rows = [{"id": i, "name": names.get(i)} for i in ids]
        emit(args, rows, {"total": len(rows), "source": "local"})
        return EXIT_OK
    pid = resolvelib.resolve_project(client, args.project)
    if args.bookmark_cmd == "add":
        if pid not in ids:
            ids.append(pid)
        action = "added"
    else:
        ids = [i for i in ids if i != pid]
        action = "removed"
    store[key] = ids
    _save_bookmarks(store)
    emit(args, {"action": action, "id": pid, "bookmarks": ids})
    return EXIT_OK


PROJECT_LIST_FIELDS = ["id", "identifier", "name", "status", "parent", "updated_on"]


def cmd_project_list(args) -> int:
    client, cfg = make_client(args)
    params = {}
    if args.status:
        params["status"] = args.status
    include = args.include or ""
    if include:
        params["include"] = include
    t0 = time.time()
    if getattr(args, "all", False):
        projects, meta = client.get_all("/projects.json", params)
    else:
        # 默认一页：项目少时也够用，项目多时不至于把 100KB 嵌套对象灌进上下文
        params["limit"] = args.limit or 25
        data = client.get("/projects.json", params) or {}
        projects = data.get("projects", [])
        meta = {"total": data.get("total_count"), "returned": len(projects)}
    audit_call(args, client, "GET", "/projects.json", params, t0=t0)
    if getattr(args, "bookmarked", False):
        keep = set(bookmarked_ids(client))
        projects = [p for p in projects if p.get("id") in keep]
        meta = dict(meta, bookmarked_only=True, returned=len(projects))
    if not getattr(args, "full", False):
        projects = output.restrict_fields(projects, PROJECT_LIST_FIELDS)
        meta = dict(meta, summary_projection=True, fields=PROJECT_LIST_FIELDS)
    emit(args, projects, meta_with_warnings(meta, []), md=_md_projects(projects) if args.md else None)
    return EXIT_OK


def _md_projects(projects) -> str:
    rows = [[p.get("id"), p.get("identifier"), p.get("name"),
             "公开" if p.get("is_public") else "私有",
             (p.get("created_on") or "")[:10]] for p in projects]
    return output.md_table(["ID", "identifier", "名称", "可见性", "创建"], rows, "项目列表")


def cmd_project_show(args) -> int:
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.id)
    params = {"include": args.include} if args.include else None
    t0 = time.time()
    data = client.get(f"/projects/{pid}.json", params)
    audit_call(args, client, "GET", f"/projects/{pid}.json", params, t0=t0)
    emit(args, (data or {}).get("project", data))
    return EXIT_OK


def cmd_project_info(args) -> int:
    """项目配置包（基础信息/跟踪器/模块/分类/成员/版本），缓存 1h，--refresh 强制重取。"""
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.id)
    bundle = resolvelib.project_bundle(client, pid)
    if getattr(args, "section", None):
        sec = args.section
        if sec not in ("trackers", "modules", "categories", "members", "versions", "basic"):
            raise RedmineError("BAD_SECTION", f"没有这一段: {sec}",
                               hint="可选: basic/trackers/modules/categories/members/versions",
                               exit_code=EXIT_USAGE)
        payload = ({"id": bundle["id"], "identifier": bundle["identifier"],
                    "name": bundle["name"], "status": bundle["status"],
                    "parent": bundle["parent"], "updated_on": bundle["updated_on"]}
                   if sec == "basic" else bundle[sec])
        emit(args, payload)
        return EXIT_OK
    emit(args, bundle)
    return EXIT_OK


def cmd_project_update(args) -> int:
    """修改项目基本信息（PUT /projects/:id.json）。需要管理权限，无权限时报错并提示。"""
    te: dict = {}
    if args.name:
        te["name"] = args.name
    if args.desc is not None:
        te["description"] = args.desc
    if args.is_public is not None:
        te["is_public"] = args.is_public
    if args.inherit_members is not None:
        te["inherit_members"] = args.inherit_members
    if not te:
        raise RedmineError("NOTHING_TO_UPDATE",
                           "未指定任何要修改的字段（--name/--desc/--is-public/--inherit-members）",
                           exit_code=EXIT_USAGE)
    client, cfg = make_client(args)
    # 先取原值做预览（404/无权限在这里暴露）
    t0 = time.time()
    cur = client.get(f"/projects/{args.id}.json")
    audit_call(args, client, "GET", f"/projects/{args.id}.json", t0=t0)
    cur_p = (cur or {}).get("project", {})

    path = f"/projects/{args.id}.json"
    payload = {"project": te}
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path,
                   "current": {k: cur_p.get(k) for k in ("name", "description", "is_public")},
                   "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    changes = "; ".join(f"{k}: {cur_p.get(k)!r} → {v!r}" for k, v in te.items())
    confirm_or_exit(args, f"修改项目 #{args.id}（{changes}）")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    resolvelib.invalidate(client, "project")   # 名称可能变了，解析缓存立刻失效
    emit(args, {"id": args.id, "updated": te})
    return EXIT_OK

def cmd_project_members(args) -> int:
    client, cfg = make_client(args)
    args.id = resolvelib.resolve_project(client, args.id)
    warnings = []
    t0 = time.time()
    cached = resolvelib.project_bundle(client, args.id)["members"]
    audit_call(args, client, "GET", f"/projects/{args.id}/memberships.json", t0=t0)
    out_rows = []
    for m in cached:
        out_rows.append({
            "membership_id": m.get("membership_id"),
            "user_id": m.get("id"),
            "name": m.get("name") or f"#{m.get('id')}",
            "type": m.get("type") or "user",
            "roles": list(dict.fromkeys(m.get("roles") or [])),
            "inherited": m.get("inherited") or [],
        })
    # 需要更多用户属性时才试 /users.json（大概率 403）
    if args.with_users:
        try:
            client.get("/users.json", {"limit": 1})
            warnings.append("/users.json 可访问（管理员）")
        except RedmineError:
            warnings.append("/users.json 不可访问（非管理员），成员信息来自 memberships.json 降级")
    emit(args, out_rows,
         meta_with_warnings({"total": len(out_rows)}, warnings),
         md=output.md_table(["membership", "user", "姓名", "类型", "角色"],
                            [[r["membership_id"], r["user_id"], r["name"], r["type"],
                              ",".join(r["roles"])] for r in out_rows], "项目成员") if args.md else None)
    return EXIT_OK

def cmd_project_versions(args) -> int:
    client, cfg = make_client(args)
    args.id = resolvelib.resolve_project(client, args.id)
    params = {}
    if args.status:
        params["status"] = args.status
    t0 = time.time()
    data = client.get(f"/projects/{args.id}/versions.json", params)
    audit_call(args, client, "GET", f"/projects/{args.id}/versions.json", params, t0=t0)
    versions = (data or {}).get("versions", [])
    rows = []
    for v in versions:
        est = num.parse_hours(v.get("estimated_hours"))
        spent = num.parse_hours(v.get("spent_hours"))
        rows.append({
            "id": v.get("id"), "name": v.get("name"), "status": v.get("status"),
            "due_date": v.get("due_date"), "sharing": v.get("sharing"),
            "estimated_hours": est, "spent_hours": spent,
            "description": v.get("description"),
        })
    emit(args, rows,
         md=output.md_table(["ID", "版本", "状态", "到期", "预估", "已用"],
                            [[r["id"], r["name"], r["status"], r["due_date"],
                              num.fmt_hours(r["estimated_hours"]),
                              num.fmt_hours(r["spent_hours"])] for r in rows], "版本/里程碑") if args.md else None)
    return EXIT_OK


# ================================================================ issue

ISSUE_LIST_FILTERS = ("tracker_id", "priority_id", "status_id", "assigned_to_id",
                       "parent_id", "project_id", "subproject_id", "author_id")

# ================================================================ issue

ISSUE_LIST_FILTERS = ("tracker_id", "priority_id", "status_id", "assigned_to_id",
                       "parent_id", "project_id", "subproject_id", "author_id")


def _issue_summary(issue: dict) -> dict:
    """issue list 的 JSON 默认投影：只回决策需要的字段（--full 取原始对象）。"""
    return {
        "id": issue.get("id"),
        "project": output.pick(issue, "project", "name"),
        "tracker": output.pick(issue, "tracker", "name"),
        "status": output.pick(issue, "status", "name"),
        "priority": output.pick(issue, "priority", "name"),
        "assigned_to": output.pick(issue, "assigned_to", "name"),
        "subject": issue.get("subject"),
        "due_date": issue.get("due_date"),
        "done_ratio": issue.get("done_ratio"),
        "updated_on": issue.get("updated_on"),
    }


def cmd_issue_list(args) -> int:
    client, cfg = make_client(args)
    project_explicit = bool(args.project)
    if not args.project:
        args.project = default_project_of(cfg)
    if args.project:
        args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    params: dict = {}
    warnings_list: list = []
    if args.project:
        params["project_id"] = args.project
    query_id = None
    if getattr(args, "query", None) is not None:
        query_id = resolvelib.resolve_query(client, args.query, args.project)
        params["query_id"] = query_id
    else:
        params["status_id"] = args.status or "open"
    if args.assigned:
        params["assigned_to_id"] = args.assigned
    if args.tracker:
        params["tracker_id"] = args.tracker
    if args.priority:
        params["priority_id"] = args.priority
    if args.parent:
        params["parent_id"] = args.parent
    if args.no_subproject:
        params["subproject_id"] = "!*"
    if args.updated_since:
        params["updated_on"] = f">={args.updated_since}"  # urlencode 处理特殊字符
    if args.due_before:
        params["due_date"] = f"<={args.due_before}"
    if getattr(args, "fixed_version", None):
        params["fixed_version_id"] = args.fixed_version
    for cf in args.cf or []:
        k, _, v = cf.partition("=")
        params[f"cf_{k}"] = v
    if query_id is not None:
        if not project_explicit:
            # 默认项目只对「自己拼条件」生效，不能偷偷缩小已存查询的范围
            params.pop("project_id", None)
        ignored = [k for k in ("status_id", "assigned_to_id", "tracker_id", "priority_id",
                               "parent_id", "updated_on", "due_date", "fixed_version_id")
                   if k in params]
        ignored += [k for k in params if str(k).startswith("cf_")]
        for k in ignored:
            params.pop(k, None)
        flags = {"--status": args.status, "--assigned": args.assigned,
                 "--tracker": args.tracker, "--priority": args.priority,
                 "--parent": args.parent, "--updated-since": args.updated_since,
                 "--due-before": args.due_before, "--cf": args.cf,
                 "--fixed-version": getattr(args, "fixed_version", None)}
        passed = [k for k, v in flags.items() if v]
        if ignored or passed:
            warnings_list.append(
                f"已存查询 #{query_id} 自带筛选条件，以下参数被忽略: "
                f"{', '.join(passed or ignored)}")
    if args.sort:
        params["sort"] = args.sort
    if args.include:
        params["include"] = args.include  # 列表仅支持 attachments/relations
    if not args.all:
        params["limit"] = args.limit or 25

    t0 = time.time()
    if args.all:
        issues, meta = client.get_all("/issues.json", params)
    else:
        data = client.get("/issues.json", params)
        issues = (data or {}).get("issues", [])
        meta = {"total": (data or {}).get("total_count"), "returned": len(issues),
                "endpoint": "/issues.json"}
    audit_call(args, client, "GET", "/issues.json", params, t0=t0)
    if not args.md and not getattr(args, "full", False):
        issues = [_issue_summary(i) for i in issues]   # 列表默认只回摘要字段，省 token
    meta = dict(meta, query_id=query_id) if query_id is not None else meta
    emit(args, issues, meta_with_warnings(meta, warnings_list),
         md=output.md_table(
             ["#", "状态", "跟踪", "进度", "指派", "主题", "到期"],
             [output.fmt_issue_row(i) for i in issues], "问题列表") if args.md else None)
    return EXIT_OK


def _md_issue(issue: dict, max_desc: int | None) -> str:
    """issue show --md：人读摘要（标题行 + 关键字段 + 描述 + 最近 3 条评论）。"""
    desc = issue.get("description") or ""
    if max_desc and len(desc) > max_desc:
        desc = desc[:max_desc] + f"…(已截断，原文 {len(desc)} 字，--full 查看完整)"
    p = output.pick
    facts = [f"状态：{p(issue, 'status', 'name', default='?')}",
             f"跟踪：{p(issue, 'tracker', 'name', default='?')}",
             f"优先级：{p(issue, 'priority', 'name', default='?')}",
             f"指派：{p(issue, 'assigned_to', 'name', default='未指派')}",
             f"进度：{issue.get('done_ratio', 0)}%",
             f"到期：{issue.get('due_date') or '-'}",
             f"更新：{issue.get('updated_on') or '-'}"]
    parent = p(issue, "parent", "id")
    if parent:
        facts.append(f"父任务：#{parent}")
    lines = [f"## #{issue.get('id')} {issue.get('subject')}", "", "- " + " | ".join(facts)]
    if desc:
        lines += ["", "### 描述", desc]
    all_j = issue.get("journals") or []
    noted = [j for j in all_j if (j.get("notes") or "").strip()]
    if noted:
        lines += ["", f"### 最近评论（共 {len(all_j)} 条，显示最近 {min(3, len(noted))} 条）"]
        for j in noted[-3:]:
            who = p(j, "user", "name", default=str(p(j, "user", "id", default="?")))
            lines.append(f"- {j.get('created_on')} {who}：{(j.get('notes') or '').strip()}")
    return "\n".join(lines)


def cmd_issue_show(args) -> int:
    client, cfg = make_client(args)
    include = args.include
    brief = bool(getattr(args, "brief", False))
    if (brief or args.md) and not include:
        include = "journals"      # 摘要/markdown 需要评论
    params = {"include": include} if include else None
    t0 = time.time()
    data = client.get(f"/issues/{args.id}.json", params)
    audit_call(args, client, "GET", f"/issues/{args.id}.json", params, t0=t0)
    issue = (data or {}).get("issue", data)
    full = bool(getattr(args, "full", False))
    max_desc = None if full else getattr(args, "max_desc", 500)
    if args.md:
        emit(args, None, md=_md_issue(issue, max_desc))
        return EXIT_OK
    if brief:
        payload = output.brief_issue(issue)
    else:
        payload = output.truncate_descriptions(issue, max_desc)
    if isinstance(payload, dict):
        payload = dict(payload, url=f"{client.base_url}/issues/{args.id}")
    emit(args, payload)
    return EXIT_OK


def _issue_payload_from_args(args) -> dict:
    issue: dict = {}
    if getattr(args, "project", None):
        issue["project_id"] = args.project
    if getattr(args, "tracker", None):
        issue["tracker_id"] = args.tracker
    if getattr(args, "subject", None):
        issue["subject"] = args.subject
    if getattr(args, "desc_file", None):
        issue["description"] = open(os.path.expanduser(args.desc_file), encoding="utf-8").read()
    elif getattr(args, "desc", None):
        issue["description"] = args.desc
    if getattr(args, "assignee", None):
        issue["assigned_to_id"] = args.assignee
    if getattr(args, "priority", None):
        issue["priority_id"] = args.priority
    if getattr(args, "category", None):
        issue["category_id"] = args.category
    if getattr(args, "version", None):
        issue["fixed_version_id"] = args.version
    if getattr(args, "parent", None):
        issue["parent_issue_id"] = args.parent
    if getattr(args, "estimate", None):
        issue["estimated_hours"] = args.estimate
    if getattr(args, "due", None):
        issue["due_date"] = args.due
    if getattr(args, "status", None):
        issue["status_id"] = args.status
    if getattr(args, "progress", None) is not None:
        issue["done_ratio"] = args.progress
    if getattr(args, "is_private", False):
        issue["is_private"] = True
    if getattr(args, "watcher_ids", None):
        issue["watcher_user_ids"] = args.watcher_ids
    for cf in args.cf or []:
        k, _, v = cf.partition("=")
        issue.setdefault("custom_fields", []).append({"id": int(k), "value": v})
    if args.note:
        issue["notes"] = args.note
    if args.private_note:
        issue["notes"] = args.private_note
        issue["private_notes"] = True
    return issue


def cmd_issue_create(args) -> int:
    if not args.subject:
        raise RedmineError("MISSING_SUBJECT", "issue create 需要 --subject", exit_code=EXIT_USAGE)
    if args.desc_stdin:
        if args.desc or args.desc_file:
            raise RedmineError("CONFLICT_DESC", "--desc-stdin 不能与 --desc/--desc-file 同时使用",
                               exit_code=EXIT_USAGE)
        args.desc = sys.stdin.read()
    client, cfg = make_client(args)
    if not args.project:
        args.project = default_project_of(cfg)
    if not args.project:
        raise RedmineError(
            "MISSING_PROJECT", "issue create 需要 --project",
            hint="或用 rmx config update --default-project <id|identifier> 设默认项目",
            exit_code=EXIT_USAGE)
    args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    issue = _issue_payload_from_args(args)
    path = "/issues.json"
    payload = {"issue": issue}
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "POST", "path": path, "payload": payload})
        audit_call(args, client, "POST", path, ok=True, dry_run=True)
        return EXIT_OK
    summary = f"在项目 {issue['project_id']} 创建「{issue['subject']}」"
    confirm_or_exit(args, summary)
    t0 = time.time()
    data = client.request("POST", path, body=payload)
    audit_call(args, client, "POST", path, t0=t0)
    created = (data or {}).get("issue", {})
    emit(args, {"id": created.get("id"), "subject": created.get("subject"),
                "url": f"{client.base_url}/issues/{created.get('id')}"})
    return EXIT_OK


def cmd_issue_update(args) -> int:
    client, cfg = make_client(args)
    if args.project:
        args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    issue = _issue_payload_from_args(args)
    if args.clear_assignee:
        issue["assigned_to_id"] = None
    if not issue:
        raise RedmineError("NOTHING_TO_UPDATE", "未提供任何要更新的字段", exit_code=EXIT_USAGE)
    path = f"/issues/{args.id}.json"
    payload = {"issue": issue}
    if args.dry_run:
        # update 的 dry-run 附带当前值对比
        current = {}
        try:
            cur = client.get(f"/issues/{args.id}.json")
            current = (cur or {}).get("issue", {})
        except RedmineError:
            pass
        emit(args, {"dry_run": True, "method": "PUT", "path": path,
                    "payload": payload, "current": {k: current.get(k) for k in issue}})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    summary = f"更新 #{args.id}: {', '.join(issue.keys())}"
    confirm_or_exit(args, summary)
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"updated": args.id, "fields": list(issue.keys())})
    return EXIT_OK


def cmd_issue_transition(args) -> int:
    """语义化状态流转：先校验 allowed_statuses 可达性。支持 --ids 批量。"""
    client, cfg = make_client(args)
    if getattr(args, "ids", None):
        return _transition_batch(client, args, [int(x) for x in str(args.ids).replace(" ", "").split(",") if x])
    t0 = time.time()
    data = client.get(f"/issues/{args.id}.json", {"include": "allowed_statuses"})
    audit_call(args, client, "GET", f"/issues/{args.id}.json", {"include": "allowed_statuses"}, t0=t0)
    issue = (data or {}).get("issue", {})
    allowed = issue.get("allowed_statuses", [])
    # 解析目标状态：id 或名称
    target_id = None
    if str(args.to).isdigit():
        target_id = int(args.to)
        allowed_names = [s.get("name") for s in allowed]
        if allowed and target_id not in [s.get("id") for s in allowed]:
            raise RedmineError(
                "TRANSITION_NOT_ALLOWED",
                f"状态 {target_id} 不在当前工作流允许的流转目标中（可去: {allowed_names}）",
                hint="查看可用状态: rmx meta statuses；或检查该角色的角色-工作流配置", exit_code=errmod.EXIT_INVALID)
    else:
        match = [s for s in allowed if s.get("name") == args.to]
        if not match:
            allowed_names = [s.get("name") for s in allowed]
            raise RedmineError(
                "TRANSITION_NOT_ALLOWED",
                f"状态「{args.to}」不在允许流转目标中（可去: {allowed_names or '(当前账号无法流转)'}）",
                exit_code=errmod.EXIT_INVALID)
        target_id = match[0]["id"]
    path = f"/issues/{args.id}.json"
    payload = {"issue": {"status_id": target_id}}
    if args.note:
        payload["issue"]["notes"] = args.note
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path, "payload": payload,
                    "current_status": output.pick(issue, "status", "name")})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"#{args.id} {output.pick(issue, 'status', 'name')} -> {args.to}")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"id": args.id, "from": output.pick(issue, "status", "name"), "to": args.to})
    return EXIT_OK


def _transition_batch(client, args, ids) -> int:
    """批量流转：逐条校验工作流后执行，单条失败不影响其他条目。"""
    if not ids:
        raise RedmineError("MISSING_IDS", "--ids 需要一个或多个 issue id，逗号分隔",
                           exit_code=EXIT_USAGE)
    plan, results = [], []
    for iid in ids:
        try:
            data = client.get(f"/issues/{iid}.json", {"include": "allowed_statuses"}) or {}
        except RedmineError as e:
            results.append({"id": iid, "ok": False, "code": e.code, "message": e.message})
            continue
        issue = data.get("issue", {}) or {}
        allowed = issue.get("allowed_statuses") or []
        target = None
        if str(args.to).isdigit():
            tid = int(args.to)
            if allowed and tid not in [x.get("id") for x in allowed]:
                results.append({"id": iid, "ok": False, "code": "TRANSITION_NOT_ALLOWED",
                                "message": f"可去: {[x.get('name') for x in allowed]}"})
                continue
            target = tid
        else:
            hit = [x for x in allowed if x.get("name") == args.to]
            if not hit:
                results.append({"id": iid, "ok": False, "code": "TRANSITION_NOT_ALLOWED",
                                "message": f"可去: {[x.get('name') for x in allowed] or '(无权限流转)'}"})
                continue
            target = hit[0]["id"]
        plan.append({"id": iid, "status_id": target,
                     "from": output.pick(issue, "status", "name")})
    if args.dry_run:
        emit(args, {"dry_run": True, "planned": plan, "skipped": results})
        return EXIT_OK
    confirm_or_exit(args, f"批量流转 {len(plan)} 条 → {args.to}")
    for item in plan:
        payload = {"issue": {"status_id": item["status_id"]}}
        if args.note:
            payload["issue"]["notes"] = args.note
        try:
            client.request("PUT", f"/issues/{item['id']}.json", body=payload)
            results.append({"id": item["id"], "ok": True, "from": item["from"],
                            "to_status_id": item["status_id"]})
        except RedmineError as e:
            results.append({"id": item["id"], "ok": False, "code": e.code,
                            "message": e.message})
    failed = [r for r in results if r.get("ok") is False]
    emit(args, results, {"total": len(ids), "updated": len(plan) - len(failed),
                         "failed": len(failed)})
    if failed:
        raise RedmineError("BATCH_PARTIAL", f"{len(failed)} 条流转失败",
                           hint="看 data 里的 code/message；失败的修正后可单独重试",
                           exit_code=errmod.EXIT_INVALID)
    return EXIT_OK


def cmd_issue_subtask(args) -> int:
    client, cfg = make_client(args)
    if not args.parent:
        raise RedmineError("MISSING_PARENT", "issue subtask 需要 --parent", exit_code=EXIT_USAGE)
    if not args.subject:
        raise RedmineError("MISSING_SUBJECT", "issue subtask 需要 --subject", exit_code=EXIT_USAGE)
    project_id = args.project
    if not project_id:
        # 未指定项目时继承父任务的项目（服务端必填 project_id）
        t0 = time.time()
        parent = client.get(f"/issues/{args.parent}.json") or {}
        audit_call(args, client, "GET", f"/issues/{args.parent}.json", t0=t0)
        parent_issue = parent.get("issue") or {}
        project_id = (parent_issue.get("project") or {}).get("id")
        if not project_id:
            raise RedmineError("PROJECT_REQUIRED",
                               "无法从父任务推断项目，请显式传 --project",
                               exit_code=EXIT_USAGE)
    payload = {"issue": {"project_id": project_id, "subject": args.subject,
                         "parent_issue_id": args.parent}}
    if args.tracker:
        payload["issue"]["tracker_id"] = args.tracker
    if args.assignee:
        payload["issue"]["assigned_to_id"] = args.assignee
    if args.desc:
        payload["issue"]["description"] = args.desc
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "POST", "path": "/issues.json",
                    "payload": payload})
        audit_call(args, client, "POST", "/issues.json", ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"为 #{args.parent} 创建子任务「{args.subject}」")
    t0 = time.time()
    data = client.request("POST", "/issues.json", body=payload)
    audit_call(args, client, "POST", "/issues.json", t0=t0)
    created = (data or {}).get("issue", {})
    emit(args, {"id": created.get("id"), "parent": args.parent,
                "subject": created.get("subject")})
    return EXIT_OK

def _issue_brief(client, args, issue_id, include="allowed_statuses"):
    t0 = time.time()
    data = client.get(f"/issues/{issue_id}.json", {"include": include})
    audit_call(args, client, "GET", f"/issues/{issue_id}.json", {"include": include}, t0=t0)
    return (data or {}).get("issue", {}) or {}


def _apply_status(client, args, issue_id, status_id, note=None):
    payload: dict = {"issue": {"status_id": status_id}}
    if note:
        payload["issue"]["notes"] = note
    path = f"/issues/{issue_id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path, "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"#{issue_id} 状态改为 {status_id}")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"updated": issue_id, "status_id": status_id})
    return EXIT_OK


def _target_status(client, args, issue, want_closed: bool, explicit=None):
    """在 allowed_statuses 里挑目标状态：显式指定优先，否则取第一个 is_closed 匹配的。"""
    allowed = issue.get("allowed_statuses") or []
    if not allowed:
        raise RedmineError(
            "TRANSITION_NOT_ALLOWED",
            f"服务端没有返回可流转状态（可能无权限或工作流限制）",
            hint="查看可用状态: rmx meta statuses --json；或检查角色-工作流配置",
            exit_code=errmod.EXIT_INVALID)
    if explicit not in (None, ""):
        sid = resolvelib._pick("状态", str(explicit), allowed)
        return sid
    pool = [s for s in allowed if bool(s.get("is_closed")) == want_closed]
    # 同名语义优先：关闭优先 已关闭/关闭/Closed/已完成，重开优先 新建/进行中/Reopened，
    # 避免把「已拒绝/Rejected」这类状态当成常规关闭目标。
    prefer = (["已关闭", "关闭", "Closed", "已完成", "Done"] if want_closed
              else ["新建", "New", "进行中", "In Progress", "Reopened", "重新打开"])
    if pool:
        pool.sort(key=lambda s: next((i for i, n in enumerate(prefer)
                                      if str(s.get("name", "")).lower() == n.lower()),
                                     len(prefer)))
    if not pool:
        raise RedmineError(
            "TRANSITION_NOT_ALLOWED",
            f"工作流里没有{'关闭' if want_closed else '重新打开'}可用的目标状态",
            hint=f"可去: {[s.get('name') for s in allowed]}", exit_code=errmod.EXIT_INVALID)
    return pool[0].get("id")


def cmd_issue_close(args) -> int:
    client, cfg = make_client(args)
    issue = _issue_brief(client, args, args.id)
    sid = _target_status(client, args, issue, True, args.status)
    return _apply_status(client, args, args.id, sid, args.note)


def cmd_issue_reopen(args) -> int:
    client, cfg = make_client(args)
    issue = _issue_brief(client, args, args.id)
    sid = _target_status(client, args, issue, False, args.status)
    return _apply_status(client, args, args.id, sid, args.note)


def cmd_issue_assign(args) -> int:
    client, cfg = make_client(args)
    issue = _issue_brief(client, args, args.id, include="")
    project_id = (issue.get("project") or {}).get("id")
    uid = resolvelib.resolve_user(client, args.assignee, project_id)
    payload: dict = {"issue": {"assigned_to_id": uid}}
    if args.note:
        payload["issue"]["notes"] = args.note
    path = f"/issues/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path, "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"#{args.id} 指派给 {args.assignee}（id={uid}）")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"updated": args.id, "assigned_to_id": uid})
    return EXIT_OK


def cmd_issue_comment(args) -> int:
    client, cfg = make_client(args)
    payload = {"issue": {"notes": args.note}}
    if args.private:
        payload["issue"]["private_notes"] = True
    path = f"/issues/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path, "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"给 #{args.id} 加备注（{len(args.note)} 字）")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"updated": args.id, "commented": True, "private": bool(args.private)})
    return EXIT_OK


# ================================================================ time

def _time_params(args) -> dict:
    params: dict = {}
    if args.project:
        params["project_id"] = args.project
    if getattr(args, "issue", None):
        params["issue_id"] = args.issue
    if args.user:
        params["user_id"] = args.user
    if args.from_date:
        params["from"] = args.from_date
    if args.to_date:
        params["to"] = args.to_date
    if args.spent_on:
        params["spent_on"] = args.spent_on
    return params


def cmd_time_list(args) -> int:
    client, cfg = make_client(args)
    if not args.project:
        args.project = default_project_of(cfg)
    if args.project:
        args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    params = _time_params(args)
    if getattr(args, "group", None):
        return _time_list_by_group(client, args, params)
    t0 = time.time()
    if getattr(args, "all", False):
        entries, meta = client.get_all("/time_entries.json", params)
    else:
        # 默认一页：不带时间范围的 time list 会命中全库，全量曾实测 2.6MB
        if not (args.from_date or args.to_date or args.spent_on):
            warnings_list = ["未指定时间范围（--from/--to/--spent-on），只返回最新 "
                             f"{args.limit or 25} 条；要全量加 --all，按范围查更省"]
        else:
            warnings_list = []
        params["limit"] = args.limit or 25
        data = client.get("/time_entries.json", params) or {}
        entries = data.get("time_entries", [])
        meta = {"total": data.get("total_count"), "returned": len(entries)}
        params["_warnings"] = warnings_list
    audit_call(args, client, "GET", "/time_entries.json", params, t0=t0)
    for e in entries:
        e["hours_value"] = num.parse_hours(e.get("hours"))
    emit(args, entries, meta_with_warnings(meta, params.pop("_warnings", [])),
         md=output.md_table(["#", "日期", "项目", "问题", "人", "活动", "工时", "备注"],
                            [[e.get("id"), e.get("spent_on"),
                              output.pick(e, "project", "name"),
                              output.pick(e, "issue", "id", default="-"),
                              output.pick(e, "user", "name"),
                              output.pick(e, "activity", "name"),
                              num.fmt_hours(e.get("hours_value")),
                              e.get("comments") or "-"] for e in entries],
                            "耗时记录") if args.md else None)
    return EXIT_OK


def _time_list_by_group(client, args, params) -> int:
    """按群组汇总：逐成员查同一时间窗后合并（Redmine 没有按群组过滤工时的端点）。"""
    if not (args.from_date or args.to_date or args.spent_on):
        raise RedmineError(
            "RANGE_REQUIRED",
            "按部门/群组查耗时必须给时间范围，否则等于全库扫描",
            hint="加 --from 2026-12-01 --to 2026-12-07，或 --spent-on 2026-12-08",
            exit_code=EXIT_USAGE)
    gid = resolvelib.resolve_group(client, args.group)
    members = resolvelib.group_members(client, gid)
    if not members:
        raise RedmineError("EMPTY_GROUP", f"群组 {args.group} 没有成员", exit_code=EXIT_USAGE)
    base = {k: v for k, v in params.items() if k != "user_id"}
    entries, seen, warnings_list = [], set(), []
    t0 = time.time()
    for m in members:
        p = dict(base, user_id=m["id"])
        rows, _meta = client.get_all("/time_entries.json", p)
        for e in rows:
            if e.get("id") in seen:
                continue
            seen.add(e.get("id"))
            entries.append(e)
    audit_call(args, client, "GET", "/time_entries.json", dict(base, group_id=gid), t0=t0)
    entries.sort(key=lambda e: (e.get("spent_on") or "", e.get("id") or 0), reverse=True)
    total_hours = 0.0
    for e in entries:
        e["hours_value"] = num.parse_hours(e.get("hours"))
        total_hours += e["hours_value"] or 0
        e["user_name"] = next((m["name"] for m in members
                               if m["id"] == output.pick(e, "user", "id")), None)
    if args.user:
        warnings_list.append("--user 已忽略：按群组查询会覆盖全部成员")
    meta = {"total": len(entries), "returned": len(entries), "group_id": gid,
            "group": args.group, "members": len(members),
            "hours_total": round(total_hours, 2),
            "range": {"from": args.from_date, "to": args.to_date,
                      "spent_on": args.spent_on}}
    emit(args, entries, meta_with_warnings(meta, warnings_list),
         md=output.md_table(["#", "日期", "人", "项目", "问题", "活动", "工时", "备注"],
                            [[e.get("id"), e.get("spent_on"), e.get("user_name"),
                              output.pick(e, "project", "name"),
                              output.pick(e, "issue", "id", default="-"),
                              output.pick(e, "activity", "name"),
                              num.fmt_hours(e.get("hours_value")),
                              e.get("comments") or "-"] for e in entries],
                            f"{args.group} 耗时（{args.from_date or ''}~{args.to_date or ''}，"
                            f"{len(entries)} 条 / {total_hours:g}h）") if args.md else None)
    return EXIT_OK


def cmd_time_log(args) -> int:
    if getattr(args, "batch", None):
        return _time_log_batch(args)
    if not args.hours:
        raise RedmineError("MISSING_HOURS", "time log 需要 --hours", exit_code=EXIT_USAGE)
    if bool(args.issue) == bool(args.project):
        raise RedmineError("TARGET_REQUIRED", "--issue 与 --project 必须二选一",
                           exit_code=EXIT_USAGE)
    te: dict = {"hours": float(args.hours)}
    if args.issue:
        te["issue_id"] = args.issue
    else:
        te["project_id"] = args.project
    client, cfg = make_client(args)
    if args.project:
        args.project = resolvelib.resolve_project(client, args.project)
    normalize_args(args, client, args.project)
    if args.issue is None and args.project:
        te["project_id"] = args.project
    if args.spent_on:
        te["spent_on"] = args.spent_on
    if args.activity:
        te["activity_id"] = args.activity
    if args.comment:
        if len(args.comment) > 255:
            raise RedmineError("COMMENT_TOO_LONG", "comments 上限 255 字符",
                               exit_code=EXIT_USAGE)
        te["comments"] = args.comment
    if args.user:
        te["user_id"] = args.user

    path = "/time_entries.json"
    payload = {"time_entry": te}
    if getattr(args, "dedupe", False):
        dup = _find_duplicate_time_entry(client, te)
        if dup:
            emit(args, {"skipped": True, "reason": "ALREADY_LOGGED",
                        "existing": {"id": dup.get("id"), "hours": dup.get("hours"),
                                     "spent_on": dup.get("spent_on"),
                                     "comments": dup.get("comments")},
                        "url": f"{client.base_url}/time_entries/{dup.get('id')}"},
                 {"warnings": ["已存在同人同日同工时的记录，本次未写入；"
                               "确实要记两条请去掉 --dedupe"]})
            audit_call(args, client, "POST", path, ok=True, status="skipped")
            return EXIT_OK
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "POST", "path": path, "payload": payload})
        audit_call(args, client, "POST", path, ok=True, dry_run=True)
        return EXIT_OK
    summary = f"报工 {te['hours']}h → {'issue ' + str(te['issue_id']) if args.issue else 'project ' + str(te['project_id'])}"
    confirm_or_exit(args, summary)
    t0 = time.time()
    data = client.request("POST", path, body=payload)
    audit_call(args, client, "POST", path, t0=t0)
    created = (data or {}).get("time_entry", {})
    emit(args, {"id": created.get("id"), "hours": created.get("hours"),
                "spent_on": created.get("spent_on")})
    return EXIT_OK


def _time_log_batch(args) -> int:
    """一次写多条工时（日报通常十几条，逐条跑命令既慢又容易漏）。"""
    src = args.batch
    try:
        raw = sys.stdin.read() if src == "-" else Path(os.path.expanduser(src)).read_text(encoding="utf-8")
        items = json.loads(raw)
    except (OSError, json.JSONDecodeError) as e:
        raise RedmineError("BAD_BATCH", f"批量文件读取/解析失败: {e}",
                           hint='格式: [{"issue":123,"hours":2,"activity":"开发","comment":"开发"}]',
                           exit_code=EXIT_USAGE) from None
    if isinstance(items, dict) and "items" in items:
        items = items["items"]
    if not isinstance(items, list) or not items:
        raise RedmineError("BAD_BATCH", "批量内容必须是非空数组", exit_code=EXIT_USAGE)
    client, cfg = make_client(args)
    plan = []
    for idx, it in enumerate(items):
        if not isinstance(it, dict) or not it.get("issue") or it.get("hours") in (None, ""):
            raise RedmineError("BAD_BATCH", f"第 {idx + 1} 条缺少 issue 或 hours",
                               exit_code=EXIT_USAGE)
        te = {"issue_id": int(it["issue"]), "hours": float(it["hours"])}
        if it.get("spent_on"):
            te["spent_on"] = it["spent_on"]
        if it.get("activity") not in (None, ""):
            te["activity_id"] = resolvelib.resolve_enum(client, "activity", it["activity"])
        if it.get("comment"):
            if len(str(it["comment"])) > 255:
                raise RedmineError("COMMENT_TOO_LONG", f"第 {idx + 1} 条 comments 超 255 字符",
                                   exit_code=EXIT_USAGE)
            te["comments"] = str(it["comment"])
        plan.append(te)
    if args.dry_run:
        emit(args, {"dry_run": True, "count": len(plan),
                    "payloads": [{"time_entry": p} for p in plan]})
        return EXIT_OK
    confirm_or_exit(args, f"批量报工 {len(plan)} 条")
    dedupe = args.dedupe if args.dedupe is not None else True   # 批量默认查重
    results, t0 = [], time.time()
    for i, te in enumerate(plan):
        if dedupe:
            dup = _find_duplicate_time_entry(client, te)
            if dup:
                results.append({"index": i, "skipped": True, "existing_id": dup.get("id")})
                continue
        try:
            data = client.request("POST", "/time_entries.json", body={"time_entry": te})
            created = (data or {}).get("time_entry", {})
            results.append({"index": i, "id": created.get("id"),
                            "hours": created.get("hours"),
                            "spent_on": created.get("spent_on")})
        except RedmineError as e:
            results.append({"index": i, "ok": False, "code": e.code, "message": e.message})
    audit_call(args, client, "POST", "/time_entries.json", t0=t0)
    failed = [r for r in results if r.get("ok") is False]
    skipped = [r for r in results if r.get("skipped")]
    emit(args, results, {"total": len(plan), "written": len(plan) - len(failed) - len(skipped),
                         "skipped": len(skipped), "failed": len(failed)})
    if failed:
        raise RedmineError("BATCH_PARTIAL", f"{len(failed)} 条写入失败",
                           hint="看 data 里的 code/message；失败的可以修正后单独重试",
                           exit_code=errmod.EXIT_INVALID)
    return EXIT_OK


def _find_duplicate_time_entry(client, te):
    """同人 + 同日 + 同工时 +（同活动或同备注）视为重复，用于重试幂等。"""
    params = {"spent_on": te.get("spent_on") or date.today().isoformat(), "limit": 100}
    if te.get("issue_id"):
        params["issue_id"] = te["issue_id"]
    elif te.get("project_id"):
        params["project_id"] = te["project_id"]
    params["user_id"] = te.get("user_id") or "me"
    data = client.get("/time_entries.json", params) or {}
    for e in data.get("time_entries", []):
        if num.parse_hours(e.get("hours")) != te["hours"]:
            continue
        if te.get("activity_id") is not None:
            if (e.get("activity") or {}).get("id") != te["activity_id"]:
                continue
        elif (e.get("comments") or "") != (te.get("comments") or ""):
            continue
        return e
    return None


def cmd_time_update(args) -> int:
    """修改单条耗时（PUT /time_entries/:id.json）。只改传入的字段，先 GET 原值做对比预览。"""
    client, cfg = make_client(args)
    # 先取原值（无权限/不存在会在这里报错）
    t0 = time.time()
    cur = client.get(f"/time_entries/{args.id}.json")
    audit_call(args, client, "GET", f"/time_entries/{args.id}.json", t0=t0)
    cur_te = (cur or {}).get("time_entry", {})

    te: dict = {}
    if args.hours is not None:
        te["hours"] = float(args.hours)
    if args.spent_on:
        te["spent_on"] = args.spent_on
    if args.activity:
        te["activity_id"] = args.activity
    if args.issue:
        te["issue_id"] = args.issue
    if args.comment is not None:
        if len(args.comment) > 255:
            raise RedmineError("COMMENT_TOO_LONG", "comments 上限 255 字符",
                               exit_code=EXIT_USAGE)
        te["comments"] = args.comment
    if args.user:
        te["user_id"] = args.user
    if not te:
        raise RedmineError("NOTHING_TO_UPDATE",
                           "未指定任何要修改的字段（--hours/--spent-on/--activity/--issue/--comment/--user）",
                           exit_code=EXIT_USAGE)

    path = f"/time_entries/{args.id}.json"
    payload = {"time_entry": te}
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT", "path": path,
                   "current": {"hours": cur_te.get("hours"), "spent_on": cur_te.get("spent_on"),
                               "comments": cur_te.get("comments")},
                   "payload": payload})
        audit_call(args, client, "PUT", path, ok=True, dry_run=True)
        return EXIT_OK
    changes = "; ".join(f"{k}: {cur_te.get(k)} → {v}" for k, v in te.items())
    confirm_or_exit(args, f"修改耗时 #{args.id}（{changes}）")
    t0 = time.time()
    client.request("PUT", path, body=payload)
    audit_call(args, client, "PUT", path, t0=t0)
    emit(args, {"id": args.id, "updated": te})
    return EXIT_OK

# ================================================================ 附件 / 搜索 / wiki

def _fmt_size(n) -> str:
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n/1:.1f}{unit}"
        n /= 1024.0
    return f"{n}B"


def cmd_attachment_get(args) -> int:
    client, cfg = make_client(args)
    t0 = time.time()
    data = client.get(f"/attachments/{args.id}.json")
    audit_call(args, client, "GET", f"/attachments/{args.id}.json", t0=t0)
    a = (data or {}).get("attachment", {}) or {}
    emit(args, {"id": a.get("id"), "filename": a.get("filename"),
                "filesize": a.get("filesize"), "size": _fmt_size(a.get("filesize")),
                "content_type": a.get("content_type"),
                "author": output.pick(a, "author", "name"),
                "created_on": a.get("created_on"),
                "description": a.get("description"),
                "content_url": a.get("content_url")})


def cmd_attachment_download(args) -> int:
    client, cfg = make_client(args)
    t0 = time.time()
    data = client.get(f"/attachments/{args.id}.json")
    audit_call(args, client, "GET", f"/attachments/{args.id}.json", t0=t0)
    a = (data or {}).get("attachment", {}) or {}
    url = a.get("content_url")
    if not url:
        raise RedmineError("NO_CONTENT_URL", "该附件没有 content_url，无法下载",
                           exit_code=errmod.EXIT_INVALID)
    filename = a.get("filename") or f"attachment-{args.id}"
    if str(filename).startswith(".") and not args.allow_hidden:
        raise RedmineError("HIDDEN_FILENAME",
                           f"拒绝保存隐藏文件名: {filename}",
                           hint="确实需要就加 --allow-hidden，或用 --path 指定路径",
                           exit_code=EXIT_USAGE)
    if args.path == "-" and (getattr(args, "jq", None) or getattr(args, "fields", None)):
        raise RedmineError(
            "BINARY_STDOUT_CONFLICT",
            "--path - 会把文件字节直接写到 stdout，不能同时用 --jq/--fields",
            hint="先落盘再处理：attachments download <id> -d <目录>；或去掉 --jq", exit_code=EXIT_USAGE)
    if args.path == "-":
        # 流到 stdout，供管道/二进制消费
        buf = sys.stdout.buffer
        req = client.request  # 复用认证：直接走 download 到临时文件过大，这里用 urllib
        import tempfile
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        try:
            n = client.download(url, tmp.name)
            with open(tmp.name, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    buf.write(chunk)
        finally:
            os.unlink(tmp.name)
        print(f"已下载 {n} 字节 → stdout", file=sys.stderr)
        return EXIT_OK
    if args.path:
        dest = Path(os.path.expanduser(args.path))
    else:
        dest = Path(os.path.expanduser(args.dir or ".")) / filename
    if dest.parent and not dest.parent.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and not args.clobber:
        raise RedmineError("ALREADY_EXISTS", f"目标文件已存在: {dest}",
                           hint="加 --clobber 覆盖，或换 --path", exit_code=EXIT_USAGE)
    n = client.download(url, dest)
    audit_call(args, client, "GET", url, t0=t0)
    emit(args, {"saved": str(dest), "bytes": n, "filename": filename})


def cmd_attachment_upload(args) -> int:
    client, cfg = make_client(args)
    f = Path(os.path.expanduser(args.file))
    if not f.exists():
        raise RedmineError("FILE_NOT_FOUND", f"文件不存在: {f}", exit_code=EXIT_USAGE)
    t0 = time.time()
    up = client.upload(str(f), filename=args.filename, content_type=args.content_type)
    audit_call(args, client, "POST", "/uploads.json", t0=t0)
    emit(args, {"token": up.get("token"), "filename": up.get("filename"),
                "bytes": f.stat().st_size,
                "next": "用 rmx issue attach <issue-id> --file <本地文件> 一步完成上传+关联"})


def cmd_attachment_delete(args) -> int:
    client, cfg = make_client(args)
    path = f"/attachments/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "DELETE", "path": path})
        audit_call(args, client, "DELETE", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"删除附件 #{args.id}（不可恢复）")
    t0 = time.time()
    client.request("DELETE", path)
    audit_call(args, client, "DELETE", path, t0=t0)
    emit(args, {"deleted": args.id})


def cmd_issue_attach(args) -> int:
    """上传本地文件并关联到 issue（POST /uploads.json → PUT /issues/:id.json）。"""
    client, cfg = make_client(args)
    files = args.file or []
    if not files:
        raise RedmineError("MISSING_FILE", "issue attach 需要 --file", exit_code=EXIT_USAGE)
    plan = [{"file": str(Path(os.path.expanduser(f))),
             "exists": Path(os.path.expanduser(f)).exists()} for f in files]
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "POST+PUT",
                    "path": f"/issues/{args.id}.json", "files": plan})
        return EXIT_OK
    for item in plan:
        if not item["exists"]:
            raise RedmineError("FILE_NOT_FOUND", f"文件不存在: {item['file']}",
                               exit_code=EXIT_USAGE)
    confirm_or_exit(args, f"给 #{args.id} 上传 {len(files)} 个附件")
    uploads = []
    t0 = time.time()
    for f in files:
        up = client.upload(f, content_type=args.content_type)
        uploads.append({"token": up.get("token"), "filename": up.get("filename"),
                        "content_type": args.content_type})
    client.request("PUT", f"/issues/{args.id}.json", body={"issue": {"uploads": uploads}})
    audit_call(args, client, "PUT", f"/issues/{args.id}.json", t0=t0)
    emit(args, {"issue": args.id, "attached": [u["filename"] for u in uploads]})


def cmd_issue_delete(args) -> int:
    client, cfg = make_client(args)
    path = f"/issues/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "DELETE", "path": path})
        audit_call(args, client, "DELETE", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"删除问题 #{args.id}（及子任务关联，不可恢复）")
    t0 = time.time()
    client.request("DELETE", path)
    audit_call(args, client, "DELETE", path, t0=t0)
    emit(args, {"deleted": args.id, "type": "issue"})


def cmd_time_delete(args) -> int:
    client, cfg = make_client(args)
    path = f"/time_entries/{args.id}.json"
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "DELETE", "path": path})
        audit_call(args, client, "DELETE", path, ok=True, dry_run=True)
        return EXIT_OK
    confirm_or_exit(args, f"删除耗时 #{args.id}（不可恢复）")
    t0 = time.time()
    client.request("DELETE", path)
    audit_call(args, client, "DELETE", path, t0=t0)
    emit(args, {"deleted": args.id, "type": "time_entry"})


def cmd_search(args) -> int:
    client, cfg = make_client(args)
    params = {"q": args.query, "limit": args.limit or 25}
    if args.scope:
        params["scope"] = args.scope
    if args.project:
        params["project_id"] = resolvelib.resolve_project(client, args.project)
    if args.offset:
        params["offset"] = args.offset
    t0 = time.time()
    data = client.get("/search.json", params) or {}
    audit_call(args, client, "GET", "/search.json", params, t0=t0)
    rows = []
    for r in data.get("results", []) or []:
        rows.append({"type": r.get("type"), "id": r.get("id"), "title": r.get("title"),
                     "url": r.get("url"), "datetime": r.get("datetime"),
                     "description": r.get("description")})
    meta = {"total": data.get("total_count"), "returned": len(rows),
            "offset": data.get("offset"), "limit": data.get("limit")}
    emit(args, rows, meta,
         md=output.md_table(["类型", "ID", "标题", "时间"],
                            [[r["type"], r["id"], r["title"], r["datetime"]] for r in rows],
                            f"搜索: {args.query}") if args.md else None)


def _wiki_404(e: RedmineError, what: str) -> RedmineError:
    if getattr(e, "status", None) != 404:
        return e
    return RedmineError(
        "WIKI_NOT_FOUND", f"{what}不存在或该项目未启用 Wiki 模块",
        hint="确认项目「模块」里勾选了 Wiki；页面标题要区分大小写，"
             "用 rmx wiki list <project> 查看已有页面",
        status=404, exit_code=errmod.EXIT_FORBIDDEN)


def cmd_wiki_list(args) -> int:
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.project)
    t0 = time.time()
    try:
        data = client.get(f"/projects/{pid}/wiki/index.json") or {}
    except RedmineError as e:
        raise _wiki_404(e, f"项目 {pid} 的 wiki 索引") from None
    audit_call(args, client, "GET", f"/projects/{pid}/wiki/index.json", t0=t0)
    pages = data.get("wiki_pages", []) or []
    rows = [{"title": p.get("title"), "version": p.get("version"),
             "parent": output.pick(p, "parent", "title"),
             "updated_on": p.get("updated_on")} for p in pages]
    emit(args, rows, None,
         md=output.md_table(["标题", "版本", "父页面", "更新"],
                            [[r["title"], r["version"], r["parent"], r["updated_on"]]
                             for r in rows], "Wiki 页面") if args.md else None)


def _wiki_path(pid, title):
    from urllib.parse import quote
    return f"/projects/{pid}/wiki/{quote(str(title), safe='')}.json"


def cmd_wiki_show(args) -> int:
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.project)
    path = _wiki_path(pid, args.title)
    t0 = time.time()
    try:
        data = client.get(path) or {}
    except RedmineError as e:
        raise _wiki_404(e, f"wiki 页面「{args.title}」") from None
    audit_call(args, client, "GET", path, t0=t0)
    page = data.get("wiki_page", {}) or {}
    emit(args, {"title": page.get("title"), "version": page.get("version"),
                "parent": output.pick(page, "parent", "title"),
                "author": output.pick(page, "author", "name"),
                "updated_on": page.get("updated_on"), "text": page.get("text")})


def cmd_wiki_save(args) -> int:
    text = args.text
    if args.text_file:
        text = Path(os.path.expanduser(args.text_file)).read_text(encoding="utf-8")
    elif args.text_stdin:
        text = sys.stdin.read()
    if text is None:
        raise RedmineError("MISSING_TEXT", "wiki save 需要 --text / --text-file / --text-stdin",
                           exit_code=EXIT_USAGE)
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.project)
    path = _wiki_path(pid, args.title)
    payload = {"wiki_page": {"text": text}}
    if args.comments:
        payload["wiki_page"]["comments"] = args.comments
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "PUT|POST", "path": path,
                    "text_chars": len(text)})
        return EXIT_OK
    confirm_or_exit(args, f"写入 wiki「{args.title}」（{len(text)} 字）")
    t0 = time.time()
    try:
        client.request("PUT", path, body=payload)
        method = "PUT"
    except RedmineError as e:
        if e.status != 404:
            raise
        client.request("POST", f"/projects/{pid}/wiki.json", body=payload)
        method = "POST"
    audit_call(args, client, method, path, t0=t0)
    emit(args, {"saved": args.title, "method": method, "chars": len(text)})


def cmd_wiki_delete(args) -> int:
    client, cfg = make_client(args)
    pid = resolvelib.resolve_project(client, args.project)
    path = _wiki_path(pid, args.title)
    if args.dry_run:
        emit(args, {"dry_run": True, "method": "DELETE", "path": path})
        return EXIT_OK
    confirm_or_exit(args, f"删除 wiki「{args.title}」（不可恢复）")
    t0 = time.time()
    client.request("DELETE", path)
    audit_call(args, client, "DELETE", path, t0=t0)
    emit(args, {"deleted": args.title})


# ================================================================ resolve（只换 id，不回整表）

def cmd_resolve(args) -> int:
    """名称 → id 的最小输出：只回 {kind,id,name}，避免为了一个 id 拉整张表。"""
    client, cfg = make_client(args)
    kind, value = args.kind, args.value
    if kind == "project":
        rid = resolvelib.resolve_project(client, value)
        name = next((p.get("name") for p in resolvelib.project_items(client)
                     if p.get("id") == rid), None)
    elif kind == "user":
        pid = resolvelib.resolve_project(client, args.project) if args.project else None
        rid = resolvelib.resolve_user(client, value, pid)
        name = None
        try:
            pool = (resolvelib.members_items(client, pid) if pid
                    else resolvelib.user_items(client))
            name = next((u.get("name") for u in pool if u.get("id") == rid), None)
        except RedmineError:
            pass
    elif kind == "group":
        rid = resolvelib.resolve_group(client, value)
        name = next((g.get("name") for g in resolvelib.group_items(client)
                     if g.get("id") == rid), None)
    elif kind == "query":
        pid = resolvelib.resolve_project(client, args.project) if args.project else None
        rid = resolvelib.resolve_query(client, value, pid)
        name = next((q.get("name") for q in resolvelib.query_items(client, pid)
                     if q.get("id") == rid), None)
    else:
        raise RedmineError("BAD_RESOLVE_KIND", f"不支持的类型: {kind}",
                           hint="可用: project / user / group / query",
                           exit_code=EXIT_USAGE)
    emit(args, {"kind": kind, "id": rid, "name": name})
    return EXIT_OK


# ================================================================ cache（本地名单快照）

def cmd_cache(args) -> int:
    client, cfg = make_client(args)
    if args.cache_cmd == "path":
        print(str(resolvelib.cache_dir(client)))
        return EXIT_OK
    if args.cache_cmd == "sync":
        only = [k.strip() for k in (args.only or "").split(",") if k.strip()]
        unknown = [k for k in only if k not in resolvelib.CACHE_KINDS]
        if unknown:
            raise RedmineError("UNKNOWN_CACHE_KIND", f"未知缓存类型: {unknown}",
                               hint=f"可用: {list(resolvelib.CACHE_KINDS)}",
                               exit_code=EXIT_USAGE)
        results = resolvelib.sync_cache(client, only or None,
                                        if_stale=bool(getattr(args, "if_stale", False)))
        ok = all(r.get("ok") for r in results)
        emit(args, results, {"synced": sum(1 for r in results if r.get("ok")),
                             "failed": sum(1 for r in results if not r.get("ok"))},
             md=output.md_table(["类型", "结果", "条数", "路径"],
                                [[r["kind"], "ok" if r.get("ok") else r.get("error"),
                                  r.get("count", "-"), r.get("path", "-")] for r in results],
                                "缓存同步") if args.md else None)
        return EXIT_OK if ok else EXIT_OK
    # status
    rows = resolvelib.cache_entries(client)
    emit(args, rows, {"dir": str(resolvelib.cache_dir(client))},
         md=output.md_table(["类型", "说明", "条数", "年龄", "命令TTL", "需同步", "路径"],
                            [[r["kind"], r["desc"], r["count"] if r["count"] is not None else "-",
                              f"{r['age_s']}s" if r["age_s"] is not None else "-",
                              f"{r['ttl_s']}s", "是" if r["stale"] else "否", r["path"]]
                             for r in rows], "本地缓存") if args.md else None)
    return EXIT_OK


# ================================================================ query（已存查询）

def cmd_query_list(args) -> int:
    client, cfg = make_client(args)
    pid = None
    if args.project:
        pid = resolvelib.resolve_project(client, args.project)
    t0 = time.time()
    items = resolvelib.list_queries(client, pid)
    audit_call(args, client, "GET", "/queries.json", t0=t0)
    rows = [{"id": q.get("id"), "name": q.get("name"),
             "is_public": q.get("is_public"), "project_id": q.get("project_id")}
            for q in items]
    emit(args, rows, {"total": len(rows)},
         md=output.md_table(["ID", "名称", "公开", "项目"],
                            [[r["id"], r["name"], "是" if r["is_public"] else "否",
                              r["project_id"] or "全局"] for r in rows],
                            "已存查询") if args.md else None)
    return EXIT_OK


# ================================================================ meta

def cmd_meta(args) -> int:
    client, cfg = make_client(args)
    endpoints = {
        "statuses": ("/issue_statuses.json", "issue_statuses"),
        "trackers": ("/trackers.json", "trackers"),
        "priorities": ("/enumerations/issue_priorities.json", "issue_priorities"),
        "activities": ("/enumerations/time_entry_activities.json", "time_entry_activities"),
    }
    if args.meta_cmd not in endpoints:
        raise RedmineError("BAD_META", "meta 支持 statuses/trackers/priorities/activities",
                           exit_code=EXIT_USAGE)
    path, key = endpoints[args.meta_cmd]
    if getattr(args, "refresh", False):
        kind_map = {"statuses": "status", "trackers": "tracker",
                    "priorities": "priority", "activities": "activity"}
        resolvelib.enum_items(client, kind_map[args.meta_cmd], refresh=True)
    t0 = time.time()
    data = client.get(path)
    audit_call(args, client, "GET", path, t0=t0)
    items = (data or {}).get(key, [])
    emit(args, items,
         md=output.md_table(["ID", "名称"],
                            [[i.get("id"), i.get("name")] for i in items],
                            args.meta_cmd) if args.md else None)
    return EXIT_OK


# ================================================================ raw

def cmd_raw(args) -> int:
    client, cfg = make_client(args)
    method = args.method.upper()
    path = args.path
    if not path.startswith("/"):
        path = "/" + path
    params = {}
    for kv in args.param or []:
        k, _, v = kv.partition("=")
        params[k] = v
    body = None
    if args.body_stdin:
        raw = sys.stdin.read()
        if raw.strip():
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                raise RedmineError("BAD_BODY", "--body-stdin 内容不是合法 JSON",
                                   exit_code=EXIT_USAGE)
    # 写方法同样过确认门禁（删除类操作只有这条路）
    if method in ("POST", "PUT", "DELETE"):
        if args.dry_run:
            emit(args, {"dry_run": True, "method": method, "path": path,
                        "params": params, "body": body})
            audit_call(args, client, method, path, params, ok=True, dry_run=True)
            return EXIT_OK
        confirm_or_exit(args, f"{method} {path}")
    t0 = time.time()
    data = client.request(method, path, params=params, body=body)
    audit_call(args, client, method, path, params, t0=t0)
    data, guard = _guard_bytes(data, args.max_bytes)
    emit(args, data, guard)
    return EXIT_OK


def _guard_bytes(data, max_bytes: int):
    """防止 raw 把全量响应灌进上下文：列表按条截断，dict 超限直接报错。"""
    if not max_bytes or max_bytes <= 0:
        return data, None
    size = len(json.dumps(data, ensure_ascii=False)) if data is not None else 0
    if size <= max_bytes:
        return data, None
    if isinstance(data, list):
        kept = []
        used = 2
        for item in data:
            item_size = len(json.dumps(item, ensure_ascii=False)) + 1
            if used + item_size > max_bytes:
                break
            kept.append(item)
            used += item_size
        return kept, {"truncated": True, "total": len(data), "returned": len(kept),
                      "bytes": size, "max_bytes": max_bytes,
                      "hint": "用 --param limit/offset 分页，或 --max-bytes 调大"}
    if isinstance(data, dict):
        # 常见形状 {"issues": [...], "total_count": n}：截断里面那条列表，保留外壳
        lists = [k for k, v in data.items() if isinstance(v, list)]
        if len(lists) == 1:
            k = lists[0]
            kept, guard = _guard_bytes(data[k], max_bytes)
            merged = dict(data)
            merged[k] = kept
            return merged, dict(guard or {}, container=k, bytes=size, max_bytes=max_bytes)
    raise RedmineError(
        "RESPONSE_TOO_LARGE",
        f"响应 {size} 字节，超过 --max-bytes {max_bytes}；已中止以免污染上下文",
        hint="加 --param limit=… 缩小范围，或 --max-bytes 调大；也可以 --fields/--jq 取需要的字段",
        exit_code=EXIT_USAGE)


# ================================================================ emit helper

def emit(args, data, meta=None, md=None):
    """统一输出：按全局开关做字段投影/紧凑 JSON（md 模式原样输出）。

    描述截断只由 cmd_issue_show 负责，不在这里做：dry-run 预览与非 issue 命令
    的 description 必须原样输出，否则预览与实际写入的内容不一致。
    """
    expr = getattr(args, "jq", None)
    if expr:
        # --jq 先脱敏再过滤：过滤结果里也不会带出凭据
        results = jqlib.run(expr, output.redact(data))
        print(jqlib.render(results))
        return
    if md is None:
        fields = getattr(args, "fields", None)
        if fields:
            data = output.restrict_fields(
                data, [f.strip() for f in fields.split(",") if f.strip()])
    output.emit_ok(data, meta, md=md,
                   compact=getattr(args, "compact", False),
                   quiet=getattr(args, "quiet", False))


# ================================================================ main

def _common_options(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """占位：全局参数由 main() 的 _extract_globals 预提取，此处不重复定义。"""
    return p


GLOBAL_FLAG = ("--md", "--dry-run", "--yes", "--json",
               "--compact", "--quiet", "--full", "--brief", "--refresh")
GLOBAL_VALUE = ("--profile", "--as", "--fields", "--max-desc", "--timeout",
                "--jq", "-q", "-o", "--output")


def _extract_globals(argv: list) -> tuple[dict, list]:
    """把可出现在任意位置的全局参数抽出来，剩余交给子命令 parser。"""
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
    p1.add_argument("--bookmarked", action="store_true", help="只看本地书签项目")
    p1.set_defaults(func=cmd_project_list)
    p2 = psub.add_parser("show")
    p2.add_argument("id", help="项目 id 或 identifier")
    p2.add_argument("--include")
    p2.set_defaults(func=cmd_project_show)
    pinfo = psub.add_parser("info", help="项目配置包：基础/跟踪器/模块/分类/成员/版本（缓存 1h）")
    pinfo.add_argument("id", help="项目 id / identifier / 名称")
    pinfo.add_argument("--section", help="只取一段：basic/trackers/modules/categories/members/versions")
    pinfo.set_defaults(func=cmd_project_info)
    pbk = psub.add_parser("bookmark", help="本地书签：list / add / rm（Redmine 自带书签无 API）")
    pbsub = pbk.add_subparsers(dest="bookmark_cmd")
    b1 = pbsub.add_parser("list")
    b1.set_defaults(func=cmd_project_bookmark)
    b2 = pbsub.add_parser("add")
    b2.add_argument("project")
    b2.set_defaults(func=cmd_project_bookmark)
    b3 = pbsub.add_parser("rm")
    b3.add_argument("project")
    b3.set_defaults(func=cmd_project_bookmark)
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
        mk.set_defaults(func=cmd_meta)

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
    p.add_argument("--due")
    p.add_argument("--status", help="状态 id 或名称（已解决/已关闭…）")
    p.add_argument("--progress", type=int)
    p.add_argument("--cf", action="append", help="自定义字段: <字段id>=<值>")
    p.add_argument("--note")
    p.add_argument("--private-note")


def main(argv=None) -> int:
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
    args.profile = g.get("--profile")
    args.as_user = g.get("--as")
    # -o/--output：统一格式开关（table|md / json / compact）
    fmt = (g.get("-o") or g.get("--output") or "").lower()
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
                 "meta_cmd", "cert_cmd", "attachment_cmd", "wiki_cmd", "query_cmd", "cache_cmd", "bookmark_cmd"):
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
