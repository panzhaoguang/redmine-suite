#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rmx — Redmine 套件统一 CLI 入口。

用法: scripts/rmx <command> ... [--md|--json] [--compact] [--profile NAME] [--dry-run] [--yes]

输出契约:
  成功 {"ok": true, "data": ..., "meta": {...}}
  失败 {"ok": false, "error": {"code","message","status","hint","errors"}}（stderr）

代码章节索引（便于改）:
  helpers → config/cert/mtls/setup/doctor/start → prefs → me/project → issue → time
  → report/digest/member → meta/raw → emit/parser/main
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
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import audit, config as cfglib, errors as errmod, num, output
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


def confirm_batch_gate(args, count: int) -> None:
    if count <= 5:
        return
    if not getattr(args, "confirm_batch", False):
        raise RedmineError(
            "CONFIRM_BATCH_REQUIRED",
            f"批量操作涉及 {count} 条，超过 5 条。需同时携带 --yes --confirm-batch。",
            hint="先 --dry-run 预览影响清单，确认后加 --yes --confirm-batch。",
            exit_code=EXIT_CONFIRM)


def audit_call(args, client: RedmineClient | None, method, path, params=None,
               ok=True, t0=None, dry_run=False, status=None):
    dt = int((time.time() - t0) * 1000) if t0 else 0
    key = getattr(client, "api_key", None) if client else os.environ.get("REDMINE_API_KEY")
    audit.log(cmd=args.__dict__.get("rmx_cmd", "unknown"), method=method, path=path,
              params=params, ok=ok, duration_ms=dt, dry_run=dry_run,
              api_key=key, status=status)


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
         new_cc, new_ck, cc_clear, getattr(args, "client_cert_pass_stdin", False)])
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
        "next_steps": ["rmx doctor", "rmx prefs refresh"],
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
                        "verify": ["{py} {script} doctor", "{py} {script} prefs refresh"],
                        "key_hint": "bash read -s 输入时不要按 Ctrl+V（会混入 0x16 导致 nginx 400）；程序会自动清洗并提示。",
                    },
                    "steps": [
                        "echo <你的APIKey> | py -3 scripts/rmx.py config init --url https://<Redmine地址> --api-key-stdin",
                        "仅 mTLS 站点追加: rmx mtls <user.p12> --yes（自动识别 RC2 老算法、转换并挂载）",
                        "rmx doctor 自检 → rmx prefs refresh 缓存项目列表",
                    ]})
        return EXIT_OK

    print(f"== Redmine Suite 首次配置（profile: {profile}）==", file=sys.stderr)
    url = input("1/4 Redmine 地址（如 https://redmine.example.com）: ").strip()
    if not url.startswith(("http://", "https://")):
        raise RedmineError("BAD_URL", f"url 缺少 http(s):// 前缀: {url}", exit_code=EXIT_USAGE)
    ca_bundle = None
    if args.ca_bundle:
        ca_bundle = args.ca_bundle
    elif url.startswith("https://"):
        v = input("2/4 自签/企业 CA 证书路径（没有直接回车）: ").strip()
        if v:
            ca_bundle = os.path.expanduser(v)
    api_key = getpass.getpass("3/4 API Key（输入不回显，在 Redmine「我的账号」页右侧获取）: ").strip()
    if not api_key:
        raise RedmineError("NO_API_KEY", "未提供 API Key",
                           hint="也可走管道: echo <key> | rmx config init --api-key-stdin",
                           exit_code=EXIT_AUTH)
    default_project = input("4/4 常用项目 id/identifier（回车跳过）: ").strip() or None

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
        if default_project:
            prefs = load_prefs()
            prefs["default_project"] = default_project
            save_prefs(prefs)
            result["default_project_saved"] = default_project
        try:
            rows, _m = client.get_all("/projects.json")
            prefs = load_prefs()
            _cache_projects(prefs, rows)
            result["projects_cached"] = len(rows)
        except RedmineError:
            result["projects_cached"] = "跳过（无权限或网络受限，可稍后 rmx prefs refresh）"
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


# ================================================================ prefs（个人偏好，存 ~/.redmine-suite/prefs.json）

PREFS_FILE = "prefs.json"


def _prefs_path() -> Path:
    return cfglib.home_dir() / PREFS_FILE


def load_prefs() -> dict:
    p = _prefs_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": 1, "default_project": None, "aliases": {},
            "projects": {}, "shortcuts": {}, "defaults": {}, "refreshed_at": None}


def save_prefs(prefs: dict) -> None:
    cfglib.ensure_dirs()
    fd = os.open(_prefs_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(prefs, f, ensure_ascii=False, indent=2)


def _cache_projects(prefs: dict, rows: list) -> None:
    prefs["projects"] = {
        str(p.get("id")): {"identifier": p.get("identifier"), "name": p.get("name"),
                           "status": p.get("status"), "updated_on": p.get("updated_on")}
        for p in rows if p.get("id")}
    prefs["refreshed_at"] = datetime.now().isoformat(timespec="seconds")
    save_prefs(prefs)


def resolve_project(value, profile: str | None = None):
    """别名 / identifier / 名称 → 项目 id。解析不了原样返回，交给服务端报错。"""
    if value is None or str(value).strip().isdigit():
        return value
    key = str(value).strip()
    prefs = load_prefs()
    ident = (prefs.get("aliases") or {}).get(key)
    if ident is not None:
        return str(ident)
    for pid, info in (prefs.get("projects") or {}).items():
        if key in (info.get("identifier"), info.get("name")):
            return pid
    loaded = cfglib.load_profile(profile)
    if not loaded["config"].get("api_key"):
        return value
    try:
        client = RedmineClient(loaded["config"])
        rows, _m = client.get_all("/projects.json")
    except RedmineError:
        return value
    for p in rows:
        if key in (p.get("identifier"), p.get("name")):
            _cache_projects(prefs, rows)
            return str(p["id"])
    return value


def cmd_prefs_show(args) -> int:
    prefs = load_prefs()
    stale_days = None
    if prefs.get("refreshed_at"):
        try:
            dt = datetime.now() - datetime.fromisoformat(prefs["refreshed_at"])
            stale_days = int(dt.total_seconds() // 86400)
        except Exception:
            pass
    emit(args, {"path": str(_prefs_path()),
                "default_project": prefs.get("default_project"),
                "aliases": prefs.get("aliases", {}),
                "shortcuts": prefs.get("shortcuts", {}),
                "defaults": prefs.get("defaults", {}),
                "cached_projects": len(prefs.get("projects") or {}),
                "refreshed_at": prefs.get("refreshed_at"),
                "stale_days": stale_days,
                "hint": "缓存超过 7 天建议运行 rmx prefs refresh"})
    return EXIT_OK


def cmd_prefs_set(args) -> int:
    prefs = load_prefs()
    if args.default_project is not None:
        prefs["default_project"] = args.default_project
    if args.time_activity is not None:
        prefs.setdefault("defaults", {})["time_activity_id"] = args.time_activity
    for kv in (args.kv or []):
        k, _, v = kv.partition("=")
        if not k or not v:
            raise RedmineError("BAD_KV", f"--set 需要 k=v 形式: {kv}", exit_code=EXIT_USAGE)
        prefs.setdefault("defaults", {})[k] = v
    save_prefs(prefs)
    emit(args, {"saved": True, "path": str(_prefs_path())})
    return EXIT_OK


def cmd_prefs_alias(args) -> int:
    prefs = load_prefs()
    if args.alias_cmd == "add":
        prefs.setdefault("aliases", {})[args.name] = args.target
        save_prefs(prefs)
        emit(args, {"added": {args.name: args.target},
                    "note": "此后 --project 可直接用该别名"})
    elif args.alias_cmd == "remove":
        removed = (prefs.get("aliases") or {}).pop(args.name, None)
        save_prefs(prefs)
        emit(args, {"removed": args.name, "existed": removed is not None})
    else:
        emit(args, {"aliases": prefs.get("aliases", {})})
    return EXIT_OK


def cmd_prefs_shortcut(args) -> int:
    prefs = load_prefs()
    if args.sc_cmd == "add":
        prefs.setdefault("shortcuts", {})[args.name] = args.command
        save_prefs(prefs)
        emit(args, {"added": {args.name: args.command},
                    "usage": f"rmx run {args.name} [附加参数]"})
    elif args.sc_cmd == "remove":
        existed = (prefs.get("shortcuts") or {}).pop(args.name, None) is not None
        save_prefs(prefs)
        emit(args, {"removed": args.name, "existed": existed})
    else:
        emit(args, {"shortcuts": prefs.get("shortcuts", {})})
    return EXIT_OK


def cmd_prefs_refresh(args) -> int:
    client, cfg = make_client(args)
    t0 = time.time()
    rows, meta = client.get_all("/projects.json")
    audit_call(args, client, "GET", "/projects.json", t0=t0)
    prefs = load_prefs()
    _cache_projects(prefs, rows)
    emit(args, {"refreshed": len(rows), "refreshed_at": prefs["refreshed_at"],
                "projects": [{"id": p.get("id"), "name": p.get("name"),
                              "identifier": p.get("identifier")} for p in rows]},
         meta=meta)
    return EXIT_OK


def cmd_prefs_clear(args) -> int:
    confirm_or_exit(args, "清空个人偏好 prefs.json（别名/快捷指令/项目缓存全部删除）")
    existed = _prefs_path().exists()
    if existed:
        _prefs_path().unlink()
    emit(args, {"cleared": existed})
    return EXIT_OK


_RUN_DEPTH = 0


def cmd_prefs_run(args) -> int:
    """执行保存的常用操作：rmx run <名称> [附加参数]。"""
    global _RUN_DEPTH
    prefs = load_prefs()
    cmd_str = (prefs.get("shortcuts") or {}).get(args.name)
    if not cmd_str:
        raise RedmineError("NO_SHORTCUT", f"未定义快捷指令: {args.name}",
                           hint="添加: rmx prefs shortcut add <名称> \"<完整 rmx 命令参数>\"",
                           exit_code=EXIT_USAGE)
    import shlex
    extra = [e for e in (args.extra or []) if e != "--"]
    # 继承外层全局参数（--md 等可能被 _extract_globals 提前摘走）
    if getattr(args, "md", False):
        extra.append("--md")
    if getattr(args, "dry_run", False):
        extra.append("--dry-run")
    if getattr(args, "yes", False):
        extra.append("--yes")
    if getattr(args, "confirm_batch", False):
        extra.append("--confirm-batch")
    if getattr(args, "profile", None):
        extra += ["--profile", args.profile]
    if getattr(args, "as_user", None):
        extra += ["--as", args.as_user]
    argv = shlex.split(cmd_str) + extra
    if _RUN_DEPTH >= 2:
        raise RedmineError("RUN_NESTED", "快捷指令嵌套过深（可能形成循环）", exit_code=EXIT_USAGE)
    _RUN_DEPTH += 1
    try:
        return main(argv)
    finally:
        _RUN_DEPTH -= 1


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


def cmd_start(args) -> int:
    """一条命令完成首用自检（配置 → 连通性 → 偏好），并直接给出下一步该做什么。"""
    loaded = cfglib.load_profile(args.profile)
    cfg = loaded["config"]
    problems = cfglib.validate_profile(cfg, need_key=True)
    if problems:
        emit(args, {
            "configured": False,
            "problems": problems,
            "next": ["RMX setup",
                     "echo <KEY> | RMX config init --url https://<地址> --api-key-stdin",
                     "RMX doctor"],
        })
        return EXIT_OK

    client = RedmineClient(cfg)
    timeout = getattr(args, "timeout", None)
    if timeout:
        client.timeout = timeout
    data: dict = {"configured": True, "url": cfg.get("url")}
    nxt: list[str] = []
    try:
        me = client.whoami()
        data["me"] = {"login": me.get("login"), "id": me.get("id"),
                      "admin": bool(me.get("admin"))}
    except RedmineError as e:
        data["me"] = None
        data["error"] = {"code": e.code, "message": e.message, "hint": e.hint}
        nxt.append("先修连通性：RMX doctor（证书/代理/mTLS 见 references/ca-and-tls.md）")

    prefs = load_prefs()
    data["prefs"] = {
        "default_project": prefs.get("default_project"),
        "aliases": list((prefs.get("aliases") or {}).keys()),
        "shortcuts": list((prefs.get("shortcuts") or {}).keys()),
        "cached_projects": len(prefs.get("projects") or {}),
    }
    if not prefs.get("projects"):
        nxt.append("RMX prefs refresh            # 缓存项目列表，之后可 --project 别名")
    if prefs.get("default_project") is None:
        nxt.append("RMX prefs set --default-project <id>")
    if data.get("me"):
        nxt.append("RMX issue list --assigned me --md   # 看我的待办")
        nxt.append("RMX issue list --project 1 --md --compact --fields id,subject,status")
    data["next"] = nxt
    emit(args, data)
    return EXIT_OK


LAUNCHER_MARK = "redmine-suite launcher"


def _launcher_dir_default() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "redmine-suite" / "bin"
    return Path.home() / ".local" / "bin"


def _on_path(directory: Path) -> bool:
    try:
        want = directory.resolve()
    except OSError:
        return False
    for p in os.environ.get("PATH", "").split(os.pathsep):
        try:
            if p and Path(os.path.expanduser(p)).resolve() == want:
                return True
        except OSError:
            continue
    return False


def cmd_install_launcher(args) -> int:
    """把 `rmx` 短命令装到用户目录（不改 PATH、不写系统目录）。

    同样走写操作三态门禁：--dry-run 预览 → 确认（--yes）→ 写入。
    目标位置已有非本套件生成的同名文件时拒绝覆盖（需 --force）。
    """
    suite_dir = Path(os.path.dirname(os.path.abspath(__file__))).parent
    target_dir = Path(os.path.expanduser(args.dir)) if args.dir else _launcher_dir_default()
    is_win = os.name == "nt"
    target = target_dir / ("rmx.cmd" if is_win else "rmx")
    script = suite_dir / "scripts" / "rmx.py"

    if is_win:
        content = ("@echo off\r\n"
                   f"rem {LAUNCHER_MARK}\r\n"
                   "where py >nul 2>nul\r\n"
                   "if not errorlevel 1 (\r\n"
                   f'  py -3 "{script}" %*\r\n'
                   ") else (\r\n"
                   f'  python "{script}" %*\r\n'
                   ")\r\n")
    else:
        content = ("#!/usr/bin/env sh\n"
                   f"# {LAUNCHER_MARK}\n"
                   f'script="{script}"\n'
                   'if command -v python3 >/dev/null 2>&1; then\n'
                   '  exec python3 "$script" "$@"\n'
                   'fi\n'
                   'exec python "$script" "$@"\n')

    plan = {"target": str(target), "on_path": _on_path(target_dir),
            "points_to": str(script), "already_exists": target.exists()}
    if args.dry_run:
        emit(args, {"dry_run": True, "plan": plan})
        return EXIT_OK
    if target.exists():
        try:
            is_ours = LAUNCHER_MARK in target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            is_ours = False
        if not is_ours and not args.force:
            raise RedmineError(
                "LAUNCHER_EXISTS",
                f"{target} 已存在且不是本套件生成的文件，未覆盖",
                hint="确认可覆盖后加 --force 重跑，或用 --dir 指定其他目录。",
                exit_code=EXIT_USAGE)
    confirm_or_exit(args, f"写入启动器 {target}")

    target_dir.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(content, encoding="utf-8", newline="")
    if not is_win:
        os.chmod(tmp, 0o755)
    os.replace(tmp, target)

    on_path = _on_path(target_dir)
    hint = None
    if not on_path:
        if is_win:
            hint = f"{target_dir} 不在 PATH 中：把它加入用户环境变量 PATH 后重开终端"
        else:
            hint = f"{target_dir} 不在 PATH 中：把 `export PATH=\"$PATH:{target_dir}\"` 加入 ~/.bashrc 或 ~/.zshrc"
    emit(args, {"installed": str(target), "on_path": on_path,
                "test": "rmx me" if on_path else f"{target} me", "hint": hint})
    return EXIT_OK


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
    client, cfg = make_client(args)
    t0 = time.time()
    me = client.whoami()
    audit_call(args, client, "GET", "/users/current.json", t0=t0)
    emit(args, me)
    return EXIT_OK


def cmd_project_list(args) -> int:
    client, cfg = make_client(args)
    params = {}
    if args.status:
        params["status"] = args.status
    include = args.include or ""
    if include:
        params["include"] = include
    t0 = time.time()
    projects, meta = client.get_all("/projects.json", params)
    audit_call(args, client, "GET", "/projects.json", params, t0=t0)
    emit(args, projects, meta_with_warnings(meta, []), md=_md_projects(projects) if args.md else None)
    return EXIT_OK


def _md_projects(projects) -> str:
    rows = [[p.get("id"), p.get("identifier"), p.get("name"),
             "公开" if p.get("is_public") else "私有",
             (p.get("created_on") or "")[:10]] for p in projects]
    return output.md_table(["ID", "identifier", "名称", "可见性", "创建"], rows, "项目列表")


def cmd_project_show(args) -> int:
    client, cfg = make_client(args)
    params = {"include": args.include} if args.include else None
    t0 = time.time()
    data = client.get(f"/projects/{args.id}.json", params)
    audit_call(args, client, "GET", f"/projects/{args.id}.json", params, t0=t0)
    emit(args, (data or {}).get("project", data))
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
    emit(args, {"id": args.id, "updated": te})
    return EXIT_OK


def cmd_project_members(args) -> int:
    client, cfg = make_client(args)
    warnings = []
    t0 = time.time()
    members, meta = client.get_all(f"/projects/{args.id}/memberships.json")
    audit_call(args, client, "GET", f"/projects/{args.id}/memberships.json", t0=t0)
    out_rows = []
    for m in members:
        roles = [r.get("name") for r in m.get("roles", [])]
        user = m.get("user") or m.get("group") or {}
        out_rows.append({
            "membership_id": m.get("id"),
            "user_id": user.get("id"),
            "name": user.get("name") or f"#{user.get('id')}",
            "type": "group" if m.get("group") else "user",
            "roles": roles,
            "inherited": [r.get("name") for r in m.get("roles", []) if r.get("inherited")],
        })
    # 需要更多用户属性时才试 /users.json（大概率 403）
    if args.with_users:
        try:
            client.get("/users.json", {"limit": 1})
            warnings.append("/users.json 可访问（管理员）")
        except RedmineError:
            warnings.append("/users.json 不可访问（非管理员），成员信息来自 memberships.json 降级")
    emit(args, out_rows, meta_with_warnings(meta, warnings),
         md=output.md_table(["membership", "user", "姓名", "类型", "角色"],
                            [[r["membership_id"], r["user_id"], r["name"], r["type"],
                              ",".join(r["roles"])] for r in out_rows], "项目成员") if args.md else None)
    return EXIT_OK


def cmd_project_versions(args) -> int:
    client, cfg = make_client(args)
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
    params: dict = {}
    if args.project:
        params["project_id"] = args.project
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
    emit(args, issues, meta_with_warnings(meta, []),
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
    elif brief:
        emit(args, output.brief_issue(issue))
    else:
        emit(args, output.truncate_descriptions(issue, max_desc))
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
    issue = _issue_payload_from_args(args)
    if not issue.get("project_id"):
        raise RedmineError("MISSING_PROJECT", "issue create 需要 --project", exit_code=EXIT_USAGE)

    client, cfg = make_client(args)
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
    """语义化状态流转：先校验 allowed_statuses 可达性。"""
    client, cfg = make_client(args)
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


def cmd_issue_bulk_update(args) -> int:
    client, cfg = make_client(args)
    ids = [int(x) for x in str(args.ids).replace(" ", "").split(",") if x.strip()]
    confirm_batch_gate(args, len(ids))
    issue = _issue_payload_from_args(args)
    if not issue:
        raise RedmineError("NOTHING_TO_UPDATE", "未提供任何要更新的字段", exit_code=EXIT_USAGE)
    results = []
    for iid in ids:
        path = f"/issues/{iid}.json"
        try:
            if args.dry_run:
                results.append({"id": iid, "dry_run": True})
                continue
            client.request("PUT", path, body={"issue": issue})
            audit_call(args, client, "PUT", path)
            results.append({"id": iid, "ok": True})
        except RedmineError as e:
            results.append({"id": iid, "ok": False, "error": e.to_dict()})
    failed = [r for r in results if not r.get("ok")]
    emit(args, {"requested": len(ids), "succeeded": len(ids) - len(failed),
                "failed": len(failed), "results": results},
         meta_with_warnings({}, [f"{len(failed)} 条失败"] if failed else []))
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
    params = _time_params(args)
    t0 = time.time()
    entries, meta = client.get_all("/time_entries.json", params)
    audit_call(args, client, "GET", "/time_entries.json", params, t0=t0)
    for e in entries:
        e["hours_value"] = num.parse_hours(e.get("hours"))
    emit(args, entries, meta_with_warnings(meta, []),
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


def cmd_time_summary(args) -> int:
    client, cfg = make_client(args)
    params = _time_params(args)
    t0 = time.time()
    entries, meta = client.get_all("/time_entries.json", params)
    audit_call(args, client, "GET", "/time_entries.json", params, t0=t0)

    by = args.by
    key_fn = {
        "user": lambda e: output.pick(e, "user", "name") or f"#{output.pick(e, 'user', 'id')}",
        "project": lambda e: output.pick(e, "project", "name") or f"#{output.pick(e, 'project', 'id')}",
        "activity": lambda e: output.pick(e, "activity", "name") or "?",
        "day": lambda e: e.get("spent_on") or "?",
    }.get(by)
    if key_fn is None:
        raise RedmineError("BAD_GROUP", f"--by 只支持 user/project/activity/day，收到 {by}",
                           exit_code=EXIT_USAGE)
    agg: dict = {}
    count: dict = {}
    for e in entries:
        k = key_fn(e)
        agg[k] = round(agg.get(k, 0.0) + (num.parse_hours(e.get("hours")) or 0.0), 2)
        count[k] = count.get(k, 0) + 1
    data = [{"group": k, "hours": v, "entries": count[k]}
            for k, v in sorted(agg.items(), key=lambda kv: -kv[1])]
    data.append({"group": "TOTAL", "hours": round(sum(agg.values()), 2),
                 "entries": len(entries)})
    emit(args, data,
         md=output.md_table(["分组", "工时(h)", "条数"],
                            [[d["group"], num.fmt_hours(d["hours"]), d["entries"]] for d in data],
                            f"工时汇总（按{by}）") if args.md else None)
    return EXIT_OK


def cmd_time_log(args) -> int:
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

    client, cfg = make_client(args)
    path = "/time_entries.json"
    payload = {"time_entry": te}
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


def cmd_time_activities(args) -> int:
    client, cfg = make_client(args)
    t0 = time.time()
    data = client.get("/enumerations/time_entry_activities.json")
    audit_call(args, client, "GET", "/enumerations/time_entry_activities.json", t0=t0)
    acts = (data or {}).get("time_entry_activities", [])
    emit(args, acts,
         md=output.md_table(["ID", "活动", "默认"],
                            [[a.get("id"), a.get("name"), "是" if a.get("default") else "-"]
                             for a in acts], "工时活动类型") if args.md else None)
    return EXIT_OK


# ================================================================ issue import / tree / followup

def _parse_import_plan(text: str) -> list[dict]:
    """解析批量建单计划。

    格式约定（Markdown）：
      ## 需求标题        -> 父需求；其后、下一个 ## 之前的非列表行作为描述
      - 子任务标题       -> 该父需求下的子任务
      - [ ] 子任务标题   -> 同上（复选框写法兼容）
      # 注释行           -> 忽略
    """
    import re as _re
    plans: list[dict] = []
    current: dict | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        s = line.strip()
        if not s or s.startswith("#") and not s.startswith("##"):
            if s.startswith("#") and not s.startswith("##"):
                continue
            if not s:
                continue
        if s.startswith("## "):
            if current:
                plans.append(current)
            current = {"subject": s[3:].strip(), "description": "", "children": []}
        elif s.startswith("- ") and current is not None:
            title = s[2:].strip()
            if title.startswith("[ ]"):
                title = title[3:].strip()
            elif title.startswith("[x]"):
                title = title[3:].strip()
            if title:
                current["children"].append({"subject": title})
        elif current is not None:
            current["description"] += (line + "\n").lstrip()
    if current:
        plans.append(current)
    return plans


def cmd_issue_import(args) -> int:
    if not args.file:
        raise RedmineError("MISSING_FILE", "issue import 需要 --file", exit_code=EXIT_USAGE)
    if not args.project:
        raise RedmineError("MISSING_PROJECT", "issue import 需要 --project", exit_code=EXIT_USAGE)
    plan_path = Path(os.path.expanduser(args.file))
    if not plan_path.exists():
        raise RedmineError("FILE_NOT_FOUND", f"计划文件不存在: {args.file}", exit_code=EXIT_USAGE)
    plans = _parse_import_plan(plan_path.read_text(encoding="utf-8"))
    if not plans:
        raise RedmineError("EMPTY_PLAN", "计划文件没有解析出任何「## 需求」标题",
                           hint="格式：## 需求标题 + 描述行；其下用 - 列出子任务",
                           exit_code=EXIT_USAGE)

    total = sum(1 + len(p["children"]) for p in plans)
    client, cfg = make_client(args)
    if not args.dry_run:
        # 批量导入：入口一次性确认；>5 条额外要求 --confirm-batch
        confirm_batch_gate(args, total)
        confirm_or_exit(args, f"向项目 {args.project} 批量导入 {total} 条（父需求+子任务）")
    state_file = plan_path.parent / ".rmx-import-state.json"

    # 续跑：读取已建 id
    done: dict = {}
    if args.resume and state_file.exists():
        try:
            done = json.loads(state_file.read_text(encoding="utf-8")).get("done", {})
        except Exception:
            done = {}
        output.warn(f"续跑模式：已跳过 {len(done)} 条已建记录")

    def plan_key(subject: str) -> str:
        return subject

    results = []
    state_dirty = False
    for p in plans:
        key = plan_key(p["subject"])
        dry = bool(args.dry_run)
        # 1) 父需求
        if key in done:
            parent_id = done[key]
            results.append({"subject": p["subject"], "id": parent_id, "skipped": True})
        elif dry:
            parent_id = None
            dry_payload = {"project_id": int(args.project), "subject": p["subject"]}
            if p["description"].strip():
                dry_payload["description"] = p["description"].strip()
            if args.tracker:
                dry_payload["tracker_id"] = args.tracker
            results.append({"subject": p["subject"], "dry_run": dry_payload})
        else:
            payload = {"issue": {"project_id": int(args.project), "subject": p["subject"]}}
            if p["description"].strip():
                payload["issue"]["description"] = p["description"].strip()
            if args.tracker:
                payload["issue"]["tracker_id"] = args.tracker
            if args.priority:
                payload["issue"]["priority_id"] = args.priority
            if args.version:
                payload["issue"]["fixed_version_id"] = args.version
            if args.assignee:
                payload["issue"]["assigned_to_id"] = args.assignee
            if args.dry_run:
                results.append({"subject": p["subject"], "dry_run": payload["issue"]})
                continue
            t0 = time.time()
            data = client.request("POST", "/issues.json", body=payload)
            audit_call(args, client, "POST", "/issues.json", t0=t0)
            parent_id = (data or {}).get("issue", {}).get("id")
            done[key] = parent_id
            state_dirty = True
            results.append({"subject": p["subject"], "id": parent_id})
        # 2) 子任务
        for c in p["children"]:
            ckey = f"{key}/{c['subject']}"
            if not dry and ckey in done:
                results.append({"subject": c["subject"], "id": done[ckey],
                                "parent": parent_id, "skipped": True})
                continue
            payload = {"issue": {"project_id": int(args.project),
                                 "subject": c["subject"],
                                 "parent_issue_id": parent_id}}
            if args.tracker:
                payload["issue"]["tracker_id"] = args.tracker
            if dry:
                results.append({"subject": c["subject"], "parent": parent_id,
                                "dry_run": payload["issue"]})
                continue
            t0 = time.time()
            data = client.request("POST", "/issues.json", body=payload)
            audit_call(args, client, "POST", "/issues.json", t0=t0)
            cid = (data or {}).get("issue", {}).get("id")
            done[ckey] = cid
            state_dirty = True
            results.append({"subject": c["subject"], "id": cid, "parent": parent_id})
        if state_dirty and not args.dry_run:
            state_file.write_text(json.dumps({"done": done}, ensure_ascii=False),
                                  encoding="utf-8")

    created = [r for r in results if r.get("id") and not r.get("skipped")]
    skipped = [r for r in results if r.get("skipped")]
    emit(args, {"total_planned": total, "created": len(created),
                "skipped": len(skipped), "dry_run": bool(args.dry_run),
                "results": results,
                "state_file": str(state_file) if not args.dry_run else None},
         md=output.md_table(["主题", "ID", "父", "备注"],
                            [[r["subject"], r.get("id", "-"), r.get("parent", "-"),
                              "跳过(已建)" if r.get("skipped") else
                              ("dry-run" if r.get("dry_run") else "新建")]
                             for r in results], "导入结果") if args.md else None)
    return EXIT_OK


def _build_tree(issues: list) -> dict:
    """按 parent.id 建树。返回 {children_map, by_id, roots}。"""
    by_id = {i["id"]: i for i in issues}
    children_map: dict = {}
    roots = []
    for i in issues:
        parent = (i.get("parent") or {}).get("id")
        if parent and parent in by_id:
            children_map.setdefault(parent, []).append(i["id"])
        else:
            roots.append(i["id"])
    return {"children_map": children_map, "by_id": by_id, "roots": roots}


def _weighted_progress(node_id: int, tree: dict) -> tuple[int, int | None]:
    """返回 (redmine_done_ratio, 按子任务加权进度 或 None)。"""
    issue = tree["by_id"][node_id]
    kids = tree["children_map"].get(node_id, [])
    if not kids:
        return issue.get("done_ratio", 0), None
    vals = []
    all_closed = True
    for k in kids:
        kid = tree["by_id"][k]
        w, _ = _weighted_progress(k, tree)
        vals.append(kid.get("done_ratio", 0) if w is None else w)
        if not (output.pick(kid, "status") or {}).get("is_closed", False) and \
           str(output.pick(kid, "status", "id")) not in ("5", "6"):
            all_closed = False
    if not vals:
        return issue.get("done_ratio", 0), None
    return issue.get("done_ratio", 0), round(sum(vals) / len(vals))


def _issue_is_closed(issue: dict) -> bool:
    st = output.pick(issue, "status") or {}
    return bool(st.get("is_closed"))


def cmd_issue_tree(args) -> int:
    client, cfg = make_client(args)
    t0 = time.time()
    if args.project:
        issues, meta = client.get_all("/issues.json",
                                      {"project_id": args.project, "status_id": "*"})
        audit_call(args, client, "GET", "/issues.json",
                   {"project_id": args.project, "status_id": "*"}, t0=t0)
    elif args.id:
        # 拉单条及其所有子孙：逐层 parent_id 查询，限 3 层
        root = (client.get(f"/issues/{args.id}.json") or {}).get("issue", {})
        audit_call(args, client, "GET", f"/issues/{args.id}.json", t0=t0)
        issues = [root]
        frontier = [args.id]
        for _depth in range(3):
            nxt = []
            for pid in frontier:
                kids, _m = client.get_all("/issues.json", {"parent_id": pid, "status_id": "*"})
                audit_call(args, client, "GET", "/issues.json", {"parent_id": pid}, t0=t0)
                issues.extend(kids)
                nxt.extend(k["id"] for k in kids)
            frontier = nxt
            if not frontier:
                break
        meta = {"returned": len(issues), "endpoint": f"/issues/{args.id}.json tree"}
    else:
        raise RedmineError("TARGET_REQUIRED", "issue tree 需要 --project 或 --id",
                           exit_code=EXIT_USAGE)

    tree = _build_tree(issues)
    out = []

    def walk(nid: int, depth: int, path: list):
        issue = tree["by_id"][nid]
        redmine_p, weighted = _weighted_progress(nid, tree)
        entry = {
            "id": nid, "depth": depth, "path": path + [nid],
            "subject": issue.get("subject"),
            "status": output.pick(issue, "status", "name"),
            "assigned_to": output.pick(issue, "assigned_to", "name") or "未指派",
            "due_date": issue.get("due_date"),
            "done_ratio": redmine_p,
            "weighted_progress": weighted,
        }
        out.append(entry)
        for k in tree["children_map"].get(nid, []):
            walk(k, depth + 1, path + [nid])

    for rid in tree["roots"]:
        walk(rid, 0, [])

    md_lines = []
    if args.md:
        md_lines.append("## 任务树")
        md_lines.append("")
        for e in out:
            indent = "  " * e["depth"]
            prog = f"{e['done_ratio']}%"
            if e["weighted_progress"] is not None and e["weighted_progress"] != e["done_ratio"]:
                prog += f"(按子任务加权 {e['weighted_progress']}%)"
            md_lines.append(f"- {indent}#{e['id']} [{e['status']}] {e['subject']}"
                            f" — {e['assigned_to']} | 进度 {prog} | 到期 {e['due_date'] or '-'}")
    emit(args, out, meta_with_warnings({"returned": len(out), "roots": len(tree["roots"])}, []),
         md="\n".join(md_lines) if args.md else None)
    return EXIT_OK


def cmd_issue_subtask(args) -> int:
    client, cfg = make_client(args)
    if not args.parent:
        raise RedmineError("MISSING_PARENT", "issue subtask 需要 --parent", exit_code=EXIT_USAGE)
    if not args.subject:
        raise RedmineError("MISSING_SUBJECT", "issue subtask 需要 --subject", exit_code=EXIT_USAGE)
    payload = {"issue": {"project_id": args.project, "subject": args.subject,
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


def cmd_issue_followup(args) -> int:
    """跟进清单：超期 / 长期无更新 / 子任务全完但父任务未关 / 未指派。"""
    from datetime import datetime, timedelta, timezone

    client, cfg = make_client(args)
    if not args.project:
        raise RedmineError("MISSING_PROJECT", "issue followup 需要 --project",
                           exit_code=EXIT_USAGE)
    today = datetime.now().date()
    stale_cutoff = (datetime.now() - timedelta(days=args.stale_days)).strftime("%Y-%m-%dT%H:%M")
    t0 = time.time()
    issues, meta = client.get_all("/issues.json",
                                  {"project_id": args.project, "status_id": "open"})
    audit_call(args, client, "GET", "/issues.json",
               {"project_id": args.project, "status_id": "open"}, t0=t0)

    tree = _build_tree([{**i, "id": i["id"]} for i in issues])
    overdue, stale, unassigned, parent_stuck = [], [], [], []
    id_set = set(tree["by_id"].keys())
    for i in issues:
        flags = []
        if i.get("due_date"):
            try:
                if datetime.strptime(i["due_date"], "%Y-%m-%d").date() < today:
                    flags.append("overdue")
            except ValueError:
                pass
        if (i.get("updated_on") or "")[:16] < stale_cutoff:
            flags.append("stale")
        if not i.get("assigned_to"):
            flags.append("unassigned")
        entry = {"id": i["id"], "subject": i.get("subject"),
                 "status": output.pick(i, "status", "name"),
                 "assigned_to": output.pick(i, "assigned_to", "name") or None,
                 "due_date": i.get("due_date"),
                 "updated_on": i.get("updated_on"), "flags": flags}
        if "overdue" in flags:
            days = (today - datetime.strptime(i["due_date"], "%Y-%m-%d").date()).days
            entry["overdue_days"] = days
            overdue.append(entry)
        if "stale" in flags:
            stale.append(entry)
        if "unassigned" in flags:
            unassigned.append(entry)
        # 子任务全关但父任务仍 open（父任务在本项目集合内）
        kids = tree["children_map"].get(i["id"], [])
        if kids and all(_issue_is_closed(tree["by_id"][k]) for k in kids):
            parent_stuck.append(entry)

    data = {"overdue": overdue, "stale": stale, "unassigned": unassigned,
            "parent_all_children_closed": parent_stuck,
            "stale_days": args.stale_days,
            "scanned_open": len(issues)}
    md = None
    if args.md:
        lines = [f"## 跟进清单（项目 {args.project}，扫描 open {len(issues)} 条）", ""]
        lines.append(f"### 超期（{len(overdue)}）")
        lines += [f"- #{e['id']} {e['subject']} — {e['assigned_to'] or '未指派'}"
                  f" | 到期 {e['due_date']} | 超期 {e.get('overdue_days', '?')} 天"
                  for e in overdue] or ["- 无"]
        lines.append("")
        lines.append(f"### 长期无更新（>{args.stale_days} 天，{len(stale)}）")
        lines += [f"- #{e['id']} {e['subject']} — 最后更新 {(e['updated_on'] or '')[:10]}"
                  for e in stale] or ["- 无"]
        lines.append("")
        lines.append(f"### 子任务已全部关闭但父任务未关（{len(parent_stuck)}）")
        lines += [f"- #{e['id']} {e['subject']} — {e['assigned_to'] or '未指派'}"
                  for e in parent_stuck] or ["- 无"]
        lines.append("")
        lines.append(f"### 未指派（{len(unassigned)}）")
        lines += [f"- #{e['id']} {e['subject']}" for e in unassigned] or ["- 无"]
        md = "\n".join(lines)
    emit(args, data, meta_with_warnings(meta, []), md=md)
    return EXIT_OK


# ================================================================ member load / report / digest

def cmd_member_load(args) -> int:
    """成员负载：open issue 数 + 区间工时， memberships 降级取成员。"""
    client, cfg = make_client(args)
    if not args.id:
        raise RedmineError("MISSING_PROJECT", "member load 需要 --project",
                           exit_code=EXIT_USAGE)
    project_ref = args.id
    t0 = time.time()
    members, _m = client.get_all(f"/projects/{project_ref}/memberships.json")
    audit_call(args, client, "GET", f"/projects/{project_ref}/memberships.json", t0=t0)
    warnings = []
    if not members:
        raise RedmineError("NO_MEMBERS", f"项目 {project_ref} 无可见成员",
                           hint="确认对该项目有查看权限", exit_code=errmod.EXIT_FORBIDDEN)

    # 项目维度缓存每个成员的 open issue / 工时
    params_issue = {"project_id": project_ref, "status_id": "open",
                    "limit": 100, "sort": "id"}
    t0 = time.time()
    open_issues, _m2 = client.get_all("/issues.json", params_issue)
    audit_call(args, client, "GET", "/issues.json", params_issue, t0=t0)
    params_time = {"project_id": project_ref, "limit": 100}
    if args.from_date:
        params_time["from"] = args.from_date
    if args.to_date:
        params_time["to"] = args.to_date
    t0 = time.time()
    entries, _m3 = client.get_all("/time_entries.json", params_time)
    audit_call(args, client, "GET", "/time_entries.json", params_time, t0=t0)

    open_by_user: dict = {}
    for i in open_issues:
        uid = output.pick(i, "assigned_to", "id")
        if uid:
            open_by_user[uid] = open_by_user.get(uid, 0) + 1
    hours_by_user: dict = {}
    for e in entries:
        uid = output.pick(e, "user", "id")
        hours_by_user[uid] = round(
            hours_by_user.get(uid, 0.0) + (num.parse_hours(e.get("hours")) or 0.0), 2)

    rows = []
    for m in members:
        u = m.get("user") or m.get("group") or {}
        uid = u.get("id")
        roles = ",".join(r.get("name") for r in m.get("roles", []))
        rows.append({
            "id": uid, "name": u.get("name") or f"#{uid}",
            "type": "group" if m.get("group") else "user",
            "roles": roles,
            "open_issues": open_by_user.get(uid, 0),
            "hours": hours_by_user.get(uid, 0.0),
        })
    rows.sort(key=lambda r: -r["open_issues"])
    warnings.append(f"覆盖口径：open issue {len(open_issues)} 条 / 工时记录 {len(entries)} 条（仅统计可见数据）")
    emit(args, rows, meta_with_warnings({"returned": len(rows)}, warnings),
         md=output.md_table(["成员", "类型", "角色", "待办(open)", f"工时(h)"],
                            [[r["name"], r["type"], r["roles"], r["open_issues"],
                              num.fmt_hours(r["hours"])] for r in rows],
                            f"成员负载（项目 {project_ref}）") if args.md else None)
    return EXIT_OK


def _collect_project_health(client, project_id: str, stale_days: int) -> dict:
    """项目健康度基础数据。"""
    from datetime import datetime, timedelta
    today = datetime.now().date()
    stale_cutoff = (datetime.now() - timedelta(days=stale_days)).strftime("%Y-%m-%dT%H:%M")
    open_issues, _ = client.get_all("/issues.json",
                                    {"project_id": project_id, "status_id": "open"})
    closed_issues, _ = client.get_all("/issues.json",
                                      {"project_id": project_id, "status_id": "closed"})
    overdue = [i for i in open_issues
               if i.get("due_date") and _safe_date(i["due_date"]) and
               _safe_date(i["due_date"]) < today]
    unassigned = [i for i in open_issues if not i.get("assigned_to")]
    stale = [i for i in open_issues if (i.get("updated_on") or "")[:16] < stale_cutoff]
    avg_progress = (round(sum(i.get("done_ratio", 0) for i in open_issues) / len(open_issues))
                    if open_issues else 0)
    return {"project": project_id,
            "open": len(open_issues), "closed": len(closed_issues),
            "overdue": len(overdue), "overdue_ids": [i["id"] for i in overdue][:20],
            "unassigned": len(unassigned), "unassigned_ids": [i["id"] for i in unassigned][:20],
            "stale": len(stale), "stale_days": stale_days,
            "avg_progress": avg_progress}


def _safe_date(s):
    from datetime import datetime
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def cmd_report_project(args) -> int:
    client, cfg = make_client(args)
    if not args.project:
        raise RedmineError("MISSING_PROJECT", "report project 需要 --project",
                           exit_code=EXIT_USAGE)
    health = _collect_project_health(client, args.project, args.stale_days)
    # 版本进度
    versions = []
    try:
        data = client.get(f"/projects/{args.project}/versions.json", {"status": "open"})
        versions = (data or {}).get("versions", [])
    except RedmineError as e:
        pass
    vrows = [{"name": v.get("name"), "due_date": v.get("due_date"),
              "estimated_hours": num.parse_hours(v.get("estimated_hours")),
              "spent_hours": num.parse_hours(v.get("spent_hours"))}
             for v in versions]
    md_lines = [f"## 项目健康度（{args.project}）", "",
                f"- open {health['open']} / closed {health['closed']}，平均进度 {health['avg_progress']}%",
                f"- 超期 {health['overdue']}（{health['overdue_ids'][:10] or '无'}）",
                f"- 未指派 {health['unassigned']}",
                f"- {health['stale_days']} 天无更新 {health['stale']}",
                ""]
    if vrows:
        md_lines.append("### 开放版本")
        md_lines += [f"- {v['name']} | 到期 {v['due_date'] or '-'} | "
                     f"预估 {num.fmt_hours(v['estimated_hours'])} / 已用 {num.fmt_hours(v['spent_hours'])}"
                     for v in vrows]
    emit(args, {"health": health, "open_versions": vrows},
         md="\n".join(md_lines) if args.md else None)
    return EXIT_OK


def cmd_report_dept(args) -> int:
    """跨项目汇总：--projects 逗号分隔。"""
    client, cfg = make_client(args)
    if not args.projects:
        raise RedmineError("MISSING_PROJECTS", "report dept 需要 --projects（逗号分隔）",
                           exit_code=EXIT_USAGE)
    projects = [p.strip() for p in args.projects.split(",") if p.strip()]
    rows = []
    for pid in projects:
        try:
            rows.append(_collect_project_health(client, pid, args.stale_days))
        except RedmineError as e:
            rows.append({"project": pid, "error": e.message})
    total_open = sum(r.get("open", 0) for r in rows)
    md_lines = [f"## 部门跨项目汇总（{len(projects)} 个项目）", ""]
    md_lines.append("| 项目 | open | closed | 超期 | 未指派 | 无更新 | 平均进度 |")
    md_lines.append("|---|---|---|---|---|---|---|")
    for r in rows:
        if "error" in r:
            md_lines.append(f"| {r['project']} | 错误: {r['error'][:40]} | | | | | |")
        else:
            md_lines.append(f"| {r['project']} | {r['open']} | {r['closed']} | "
                            f"{r['overdue']} | {r['unassigned']} | {r['stale']} | "
                            f"{r['avg_progress']}% |")
    md_lines.append(f"| **合计** | **{total_open}** | | | | | |")
    emit(args, rows, meta_with_warnings({"total_open": total_open}, []),
         md="\n".join(md_lines) if args.md else None)
    return EXIT_OK


def cmd_report_product(args) -> int:
    """需求池：按状态矩阵汇总某项目（或全部）的 issue 分布。"""
    client, cfg = make_client(args)
    params = {"status_id": "*", "limit": 100}
    if args.project:
        params["project_id"] = args.project
    if args.tracker:
        params["tracker_id"] = args.tracker
    t0 = time.time()
    issues, meta = client.get_all("/issues.json", params)
    audit_call(args, client, "GET", "/issues.json", params, t0=t0)
    matrix: dict = {}
    for i in issues:
        st = output.pick(i, "status", "name") or "?"
        tr = output.pick(i, "tracker", "name") or "?"
        matrix.setdefault(tr, {}).setdefault(st, 0)
        matrix[tr][st] += 1
    all_statuses = sorted({s for tr in matrix.values() for s in tr})
    rows = [[tr] + [matrix[tr].get(s, 0) for s in all_statuses] + [sum(matrix[tr].values())]
            for tr in matrix]
    md = None
    if args.md:
        lines = ["## 需求池矩阵（跟踪器 × 状态）", ""]
        lines.append("| 跟踪器 | " + " | ".join(all_statuses) + " | 合计 |")
        lines.append("|---|" + "---|" * (len(all_statuses) + 1))
        lines += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
        md = "\n".join(lines)
    emit(args, {"matrix": matrix, "total": len(issues)},
         meta_with_warnings(meta, []), md=md)
    return EXIT_OK


def cmd_report_dev(args) -> int:
    """开发者视角：我的待办 + 今日到期 + 本周工时。"""
    client, cfg = make_client(args)
    t0 = time.time()
    mine, meta = client.get_all("/issues.json",
                                {"assigned_to_id": "me", "status_id": "open"})
    audit_call(args, client, "GET", "/issues.json",
               {"assigned_to_id": "me", "status_id": "open"}, t0=t0)
    from datetime import datetime, timedelta
    today = datetime.now().date()
    week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    today_s = today.strftime("%Y-%m-%d")
    due_today = [i for i in mine if i.get("due_date") == today_s]
    overdue = [i for i in mine if i.get("due_date") and _safe_date(i["due_date"]) and
               _safe_date(i["due_date"]) < today]
    t0 = time.time()
    entries, _m2 = client.get_all("/time_entries.json", {"user_id": "me", "from": week_ago})
    audit_call(args, client, "GET", "/time_entries.json", {"user_id": "me"}, t0=t0)
    week_hours = num.sum_hours([e.get("hours") for e in entries])
    data = {"my_open": len(mine), "due_today": [i["id"] for i in due_today],
            "overdue": [i["id"] for i in overdue],
            "week_hours": week_hours,
            "issues": [{"id": i["id"], "subject": i.get("subject"),
                        "status": output.pick(i, "status", "name"),
                        "due_date": i.get("due_date"),
                        "tracker": output.pick(i, "tracker", "name")} for i in mine]}
    md_lines = [f"## 我的看板", "",
                f"- open 待办 **{len(mine)}** 条，今日到期 {len(due_today)}，超期 {len(overdue)}",
                f"- 近 7 天报工 **{num.fmt_hours(week_hours)}h**（{len(entries)} 条记录）", ""]
    md_lines.append("| # | 跟踪 | 状态 | 主题 | 到期 |")
    md_lines.append("|---|---|---|---|---|")
    md_lines += [f"| #{i['id']} | {i['tracker']} | {i['status']} | {i['subject'][:40]} | {i['due_date'] or '-'} |"
                 for i in data["issues"][:30]]
    emit(args, data, meta_with_warnings(meta, []), md="\n".join(md_lines) if args.md else None)
    return EXIT_OK


# ================================================================ digest（定时简报，只读幂等）

def _digest_cache_path(kind: str) -> Path:
    d = cfglib.ensure_dirs() / cfglib.CACHE_DIR
    return d / f"digest-{kind}-{time.strftime('%Y-%m-%d')}.md"


def cmd_digest(args) -> int:
    from datetime import datetime, timedelta
    kind = args.digest_type
    cache = _digest_cache_path(kind)
    if cache.exists() and not args.force:
        md = cache.read_text(encoding="utf-8")
        emit(args, {"cached": True, "cache_file": str(cache)},
             md=md if args.md else None)
        if args.md:
            print(f"\n> 以上内容来自缓存（{cache.name}），--force 重新生成。", file=sys.stderr)
        return EXIT_OK

    client, cfg = make_client(args)
    today = datetime.now().date()
    yesterday = today - timedelta(days=1)
    y_s, t_s = yesterday.isoformat(), today.isoformat()
    projects = [p.strip() for p in (args.projects or "").split(",") if p.strip()]

    lines: list[str] = []
    meta_counts = {}
    if kind == "daily":
        lines.append(f"# Redmine 日报 {t_s}")
        lines.append("")
        mine, _ = client.get_all("/issues.json",
                                 {"assigned_to_id": "me", "status_id": "open"})
        updated, _ = client.get_all(
            "/issues.json",
            {"assigned_to_id": "me", "status_id": "*", "limit": 100,
             "updated_on": f">={y_s}T00:00:00Z"})
        due_today, _ = client.get_all(
            "/issues.json", {"assigned_to_id": "me", "status_id": "open",
                             "due_date": f"<={t_s}"})
        hours_entries, _ = client.get_all("/time_entries.json",
                                          {"user_id": "me", "from": y_s, "to": y_s})
        h = num.sum_hours([e.get("hours") for e in hours_entries])
        lines.append(f"## 我的状态")
        lines.append(f"- open 待办 {len(mine)} 条；今日到期 {len(due_today)} 条")
        lines.append(f"- 昨日报工 **{num.fmt_hours(h)}h**（{len(hours_entries)} 条）")
        lines.append(f"- 昨日有动态 {len(updated)} 条")
        lines.append("")
        lines.append("## 今日到期 / 超期")
        for i in due_today[:20]:
            od = (_safe_date(i["due_date"]) and (_safe_date(i["due_date"]) < today))
            tag = "（超期）" if od else ""
            lines.append(f"- #{i['id']} [{output.pick(i,'status','name')}] {i['subject'][:50]} {tag}")
        if not due_today:
            lines.append("- 无")
        meta_counts = {"mine": len(mine), "due_today": len(due_today),
                       "hours_yesterday": h}
    elif kind == "weekly":
        week_start = today - timedelta(days=today.weekday())
        lines.append(f"# Redmine 周报 {week_start.isoformat()} ~ {t_s}")
        lines.append("")
        closed, _ = client.get_all(
            "/issues.json",
            {"assigned_to_id": "me", "status_id": "closed",
             "closed_on": f"><{week_start.isoformat()}|{t_s}"})
        created, _ = client.get_all(
            "/issues.json",
            {"assigned_to_id": "me", "status_id": "*",
             "created_on": f"><{week_start.isoformat()}|{t_s}"})
        entries, _ = client.get_all("/time_entries.json",
                                    {"user_id": "me", "from": week_start.isoformat(),
                                     "to": t_s})
        h = num.sum_hours([e.get("hours") for e in entries])
        lines.append(f"- 本周关闭 {len(closed)} 条，新建 {len(created)} 条，报工 **{num.fmt_hours(h)}h**")
        lines.append("")
        lines.append("## 本周关闭")
        lines += [f"- #{i['id']} {i['subject'][:60]}" for i in closed[:30]] or ["- 无"]
        meta_counts = {"closed": len(closed), "created": len(created), "hours": h}
        if not closed:
            lines.append("- 无（若口径异常，可能是 Redmine 不支持 closed_on 过滤，见 references/redmine-6x-notes.md）")
    elif kind == "overdue":
        lines.append(f"# 超期预警 {t_s}")
        lines.append("")
        overdue, _ = client.get_all(
            "/issues.json",
            {"assigned_to_id": "me", "status_id": "open", "due_date": f"<{t_s}"})
        by_assignee: dict = {}
        for i in overdue:
            who = output.pick(i, "assigned_to", "name") or "未指派"
            days = (today - _safe_date(i["due_date"])).days if _safe_date(i["due_date"]) else 0
            by_assignee.setdefault(who, []).append((i, days))
        lines.append(f"- 超期 open 共 **{len(overdue)}** 条")
        lines.append("")
        for who, items in sorted(by_assignee.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"### {who}（{len(items)} 条）")
            for i, days in items[:15]:
                lines.append(f"- #{i['id']} {i['subject'][:50]} — 超期 {days} 天")
            lines.append("")
        meta_counts = {"overdue": len(overdue)}
    else:
        raise RedmineError("BAD_DIGEST_TYPE", f"--type 只支持 daily/weekly/overdue",
                           exit_code=EXIT_USAGE)

    md = "\n".join(lines)
    if projects:
        md += f"\n\n> 范围项目: {', '.join(projects)}\n"
    if not args.md and False:
        pass
    # 写缓存
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(md, encoding="utf-8")
    except OSError as e:
        output.warn(f"简报缓存写入失败（不影响输出）: {e}")
    emit(args, {"type": kind, "date": t_s, "cached": False,
                "stats": meta_counts, "cache_file": str(cache)},
         md=md if args.md else None)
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
    emit(args, data)
    return EXIT_OK


# ================================================================ emit helper

def emit(args, data, meta=None, md=None):
    """统一输出：按全局开关做字段投影/紧凑 JSON（md 模式原样输出）。

    描述截断只由 cmd_issue_show 负责，不在这里做：dry-run 预览与非 issue 命令
    的 description 必须原样输出，否则预览与实际写入的内容不一致。
    """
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


GLOBAL_FLAG = ("--md", "--dry-run", "--yes", "--confirm-batch", "--json",
               "--compact", "--quiet", "--full", "--brief")
GLOBAL_VALUE = ("--profile", "--as", "--fields", "--max-desc", "--timeout")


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
                raise SystemExit(f"{a} 需要一个参数")
            g[a] = argv[i + 1]
            i += 2
        else:
            rest.append(a)
            i += 1
    return g, rest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rmx", description="Redmine 套件 CLI")

    sub = parser.add_subparsers(dest="cmd")

    # config
    sub_parser = sub.add_parser("config")
    psub = sub_parser.add_subparsers(dest="config_cmd")
    p1 = psub.add_parser("init")
    p1.add_argument("--url")
    p1.add_argument("--api-key-stdin", action="store_true",
                    help="API Key 从 stdin 读（自动清洗混入的控制字符；echo <key> | rmx config init --api-key-stdin）")
    p1.add_argument("--ca-bundle")
    p1.add_argument("--no-verify-tls", action="store_true")
    p1.add_argument("--client-cert", help="mTLS 客户端证书 PEM 路径（含私钥或配合 --client-key）")
    p1.add_argument("--client-key", help="mTLS 客户端私钥 PEM 路径（证书已含私钥时可省略）")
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
    pu.add_argument("--client-cert", help="mTLS 客户端证书 PEM 路径（含私钥或配合 --client-key）")
    pu.add_argument("--client-key", help="mTLS 客户端私钥 PEM 路径")
    pu.add_argument("--client-cert-clear", action="store_true", help="清除客户端证书配置")
    pu.add_argument("--client-cert-pass-stdin", action="store_true",
                    help="客户端证书密码从 stdin 读（空串表示清除已存密码）")
    pu.set_defaults(func=cmd_config_update)

    # cert：客户端证书辅助（mTLS）
    pc = sub.add_parser("cert", help="客户端证书辅助命令（mTLS）")
    pcsub = pc.add_subparsers(dest="cert_cmd")
    pf = pcsub.add_parser("from-p12",
                          help="把 PKCS#12/pfx 转成 PEM（证书+私钥同文件，一次性步骤，内部调 openssl）")
    pf.add_argument("p12", help="p12/pfx 文件路径")
    pf.add_argument("--out", help="输出 PEM 路径（默认 <配置目录>/certs/client.pem，绝不写入 skill 目录）")
    pf.add_argument("--pass-stdin", action="store_true",
                    help="p12 密码从 stdin 读（默认按空密码处理）")
    pf.add_argument("--legacy", action="store_true",
                    help="强制使用 -legacy（一般无需指定，程序会自动识别 RC2/3DES 老算法）")
    pf.set_defaults(func=cmd_cert_from_p12)

    pm = sub.add_parser("mtls", help="一步配置 mTLS 客户端证书（p12/pfx → PEM → 挂载 → 验证）")
    pm.add_argument("p12", help="p12/pfx 文件路径")
    pm.add_argument("--out", help="输出 PEM 路径（默认 <配置目录>/certs/client.pem）")
    pm.add_argument("--pass-stdin", action="store_true", help="p12 密码从 stdin 读")
    pm.set_defaults(func=cmd_mtls_setup)

    psu = sub.add_parser("setup")
    psu.add_argument("--force", action="store_true", help="已配置时仍重新引导")
    psu.add_argument("--non-interactive", action="store_true", help="非交互模式，输出引导步骤")
    psu.set_defaults(func=cmd_setup)
    sub.add_parser("doctor").set_defaults(func=cmd_doctor)
    sub.add_parser("start", help="首用自检：配置+连通+偏好，并给出下一步").set_defaults(func=cmd_start)
    pi = sub.add_parser("install", help="把 rmx 短命令装到用户目录（不改 PATH）")
    pi.add_argument("--dir", help="安装目录（默认 ~/.local/bin，Windows 为 %LOCALAPPDATA%\\redmine-suite\\bin）")
    pi.add_argument("--force", action="store_true", help="覆盖非本套件生成的同名文件")
    pi.set_defaults(func=cmd_install_launcher)
    sub.add_parser("me").set_defaults(func=cmd_me)

    # prefs（个人偏好，不属于 skill 内容，存 ~/.redmine-suite/prefs.json）
    p = sub.add_parser("prefs")
    psub = p.add_subparsers(dest="prefs_cmd")
    psub.add_parser("show").set_defaults(func=cmd_prefs_show)
    ps = psub.add_parser("set")
    ps.add_argument("--default-project", help="常用项目 id/identifier")
    ps.add_argument("--time-activity", type=int, help="默认报工活动 id")
    ps.add_argument("--set", nargs="*", metavar="k=v", dest="kv", help="其他常用默认值")
    ps.set_defaults(func=cmd_prefs_set)
    pa = psub.add_parser("alias")
    pasub = pa.add_subparsers(dest="alias_cmd")
    paa = pasub.add_parser("add"); paa.add_argument("name"); paa.add_argument("target")
    paa.set_defaults(func=cmd_prefs_alias)
    par = pasub.add_parser("remove"); par.add_argument("name")
    par.set_defaults(func=cmd_prefs_alias)
    pasub.add_parser("list").set_defaults(func=cmd_prefs_alias)
    psc = psub.add_parser("shortcut")
    scsub = psc.add_subparsers(dest="sc_cmd")
    sca = scsub.add_parser("add"); sca.add_argument("name"); sca.add_argument("command")
    sca.set_defaults(func=cmd_prefs_shortcut)
    scr = scsub.add_parser("remove"); scr.add_argument("name")
    scr.set_defaults(func=cmd_prefs_shortcut)
    scsub.add_parser("list").set_defaults(func=cmd_prefs_shortcut)
    psub.add_parser("refresh").set_defaults(func=cmd_prefs_refresh)
    pclr = psub.add_parser("clear")
    pclr.set_defaults(func=cmd_prefs_clear)
    prn = psub.add_parser("run", help="执行保存的快捷指令（同顶层 run）")
    prn.add_argument("name")
    prn.add_argument("extra", nargs=argparse.REMAINDER, help="附加参数（前面加 -- 分隔）")
    prn.set_defaults(func=cmd_prefs_run)
    # 顶层 run：快捷指令直接入口
    prn2 = sub.add_parser("run")
    prn2.add_argument("name")
    prn2.add_argument("extra", nargs=argparse.REMAINDER, help="附加参数（前面加 -- 分隔）")
    prn2.set_defaults(func=cmd_prefs_run)

    # project
    p = sub.add_parser("project")
    psub = p.add_subparsers(dest="project_cmd")
    p1 = psub.add_parser("list")
    p1.add_argument("--status")
    p1.add_argument("--include")
    p1.set_defaults(func=cmd_project_list)
    p2 = psub.add_parser("show")
    p2.add_argument("id")
    p2.add_argument("--include")
    p2.set_defaults(func=cmd_project_show)
    ppu = psub.add_parser("update", help="修改项目基本信息（需管理权限，dry-run 可预览）")
    ppu.add_argument("id")
    ppu.add_argument("--name")
    ppu.add_argument("--desc", help="项目描述")
    ppu.add_argument("--is-public", dest="is_public", action="store_true", default=None)
    ppu.add_argument("--no-is-public", dest="is_public", action="store_false")
    ppu.add_argument("--inherit-members", dest="inherit_members", action="store_true", default=None)
    ppu.add_argument("--no-inherit-members", dest="inherit_members", action="store_false")
    ppu.set_defaults(func=cmd_project_update)
    p3 = psub.add_parser("members")
    p3.add_argument("id")
    p3.add_argument("--with-users", action="store_true")
    p3.set_defaults(func=cmd_project_members)
    p4 = psub.add_parser("versions")
    p4.add_argument("id")
    p4.add_argument("--status")
    p4.set_defaults(func=cmd_project_versions)
    p5 = psub.add_parser("load")
    p5.add_argument("id")
    p5.add_argument("--from", dest="from_date")
    p5.add_argument("--to", dest="to_date")
    p5.set_defaults(func=cmd_member_load)

    # issue
    p = sub.add_parser("issue")
    psub = p.add_subparsers(dest="issue_cmd")
    p1 = psub.add_parser("list")
    p1.add_argument("--project")
    p1.add_argument("--status", help="open(默认)/closed/*/具体状态id")
    p1.add_argument("--assigned", help="用户 id 或 me")
    p1.add_argument("--tracker")
    p1.add_argument("--priority")
    p1.add_argument("--parent")
    p1.add_argument("--updated-since", help="YYYY-MM-DD 或 ISO 时间戳")
    p1.add_argument("--due-before")
    p1.add_argument("--fixed-version", dest="fixed_version",
                    help="按版本收敛：fixed_version_id（数字）或 me/none")
    p1.add_argument("--cf", action="append", help="自定义字段过滤: <字段id>=<值>")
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
    p5 = psub.add_parser("transition")
    p5.add_argument("id", type=int)
    p5.add_argument("--to", required=True, help="目标状态 id 或名称")
    p5.add_argument("--note")
    p5.set_defaults(func=cmd_issue_transition)
    p6 = psub.add_parser("bulk-update")
    p6.add_argument("--ids", required=True, help="逗号分隔的 issue id")
    _add_issue_fields(p6, create=False)
    p6.set_defaults(func=cmd_issue_bulk_update)
    p7 = psub.add_parser("import")
    p7.add_argument("--file", required=True, help="计划文件（Markdown：## 需求 + - 子任务）")
    p7.add_argument("--project", required=True)
    p7.add_argument("--tracker", type=int)
    p7.add_argument("--priority", type=int)
    p7.add_argument("--assignee", type=int)
    p7.add_argument("--version", type=int)
    p7.add_argument("--resume", action="store_true", help="续跑：跳过已建条目")
    p7.set_defaults(func=cmd_issue_import)
    p8 = psub.add_parser("tree")
    p8.add_argument("--project")
    p8.add_argument("--id", type=int)
    p8.set_defaults(func=cmd_issue_tree)
    p9 = psub.add_parser("subtask")
    p9.add_argument("--parent", type=int, required=True)
    p9.add_argument("--subject", required=True)
    p9.add_argument("--project", type=int)
    p9.add_argument("--tracker", type=int)
    p9.add_argument("--assignee", type=int)
    p9.add_argument("--desc")
    p9.set_defaults(func=cmd_issue_subtask)
    p10 = psub.add_parser("followup")
    p10.add_argument("--project", required=True)
    p10.add_argument("--stale-days", type=int, default=14)
    p10.set_defaults(func=cmd_issue_followup)

    # time
    p = sub.add_parser("time")
    psub = p.add_subparsers(dest="time_cmd")
    p1 = psub.add_parser("list")
    _add_time_filters(p1)
    p1.set_defaults(func=cmd_time_list)
    p2 = psub.add_parser("summary")
    _add_time_filters(p2)
    p2.add_argument("--by", required=True, choices=["user", "project", "activity", "day"])
    p2.set_defaults(func=cmd_time_summary)
    p3 = psub.add_parser("log")
    p3.add_argument("--issue", type=int)
    p3.add_argument("--project", type=int)
    p3.add_argument("--hours", type=float, required=True)
    p3.add_argument("--spent-on", dest="spent_on", help="YYYY-MM-DD，默认今天")
    p3.add_argument("--activity", type=int, help="activity_id（无默认活动时必填）")
    p3.add_argument("--comment", help="≤255 字符")
    p3.add_argument("--user", type=int, help="代他人报工（需相应权限）")
    p3.set_defaults(func=cmd_time_log)
    ptu = psub.add_parser("update", help="修改单条耗时（先取原值对比，dry-run 可预览）")
    ptu.add_argument("id", type=int)
    ptu.add_argument("--hours", type=float)
    ptu.add_argument("--spent-on", dest="spent_on", help="YYYY-MM-DD")
    ptu.add_argument("--activity", type=int)
    ptu.add_argument("--issue", type=int, help="改挂到其他 issue")
    ptu.add_argument("--comment", help="≤255 字符")
    ptu.add_argument("--user", type=int, help="改归属人（需相应权限）")
    ptu.set_defaults(func=cmd_time_update)
    p4 = psub.add_parser("activities")
    p4.set_defaults(func=cmd_time_activities)

    # report
    p = sub.add_parser("report")
    psub = p.add_subparsers(dest="report_cmd")
    p1 = psub.add_parser("project")
    p1.add_argument("--project", required=True)
    p1.add_argument("--stale-days", type=int, default=14)
    p1.set_defaults(func=cmd_report_project)
    p2 = psub.add_parser("dept")
    p2.add_argument("--projects", required=True, help="逗号分隔的项目 id/identifier")
    p2.add_argument("--stale-days", type=int, default=14)
    p2.set_defaults(func=cmd_report_dept)
    p3 = psub.add_parser("product")
    p3.add_argument("--project")
    p3.add_argument("--tracker", type=int)
    p3.set_defaults(func=cmd_report_product)
    p4 = psub.add_parser("dev")
    p4.set_defaults(func=cmd_report_dev)

    # digest
    p = sub.add_parser("digest")
    psub = p.add_subparsers(dest="digest_cmd")
    for kind in ("daily", "weekly", "overdue"):
        pk = psub.add_parser(kind)
        pk.add_argument("--projects", help="范围项目（逗号分隔，仅标注用）")
        pk.add_argument("--force", action="store_true", help="忽略当日缓存重新生成")
        pk.set_defaults(func=cmd_digest, digest_type=kind)

    # meta
    p = sub.add_parser("meta")
    psub = p.add_subparsers(dest="meta_cmd")
    for kind in ("statuses", "trackers", "priorities", "activities"):
        psub.add_parser(kind).set_defaults(func=cmd_meta)

    # raw
    p = sub.add_parser("raw")
    p.add_argument("--method", default="GET")
    p.add_argument("--path", required=True)
    p.add_argument("--param", action="append", help="query 参数: k=v（可多次）")
    p.add_argument("--body-stdin", action="store_true", help="JSON body 从 stdin 读")
    p.set_defaults(func=cmd_raw)

    return parser


def _add_time_filters(p):
    p.add_argument("--project", help="项目 id 或 identifier")
    p.add_argument("--issue", type=int)
    p.add_argument("--user", help="用户 id 或 me")
    p.add_argument("--from", dest="from_date", help="YYYY-MM-DD")
    p.add_argument("--to", dest="to_date", help="YYYY-MM-DD")
    p.add_argument("--spent-on", dest="spent_on", help="具体某天")


def _add_issue_fields(p, create: bool):
    if create:
        p.add_argument("--subject")
        p.add_argument("--desc")
        p.add_argument("--desc-file")
        p.add_argument("--desc-stdin", action="store_true", help="描述从 stdin 读（长 PRD）")
        p.add_argument("--watcher-ids", type=lambda s: [int(x) for x in s.split(",")])
        p.add_argument("--is-private", action="store_true")
    p.add_argument("--project")
    p.add_argument("--tracker", type=int)
    p.add_argument("--priority", type=int)
    p.add_argument("--category", type=int)
    p.add_argument("--assignee", type=int)
    p.add_argument("--version", type=int)
    p.add_argument("--parent", type=int)
    p.add_argument("--estimate", type=float)
    p.add_argument("--due")
    p.add_argument("--status", type=int)
    p.add_argument("--progress", type=int)
    p.add_argument("--cf", action="append", help="自定义字段: <字段id>=<值>")
    p.add_argument("--note")
    p.add_argument("--private-note")


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    g, rest = _extract_globals(list(argv))
    parser = build_parser()
    args = parser.parse_args(rest)
    args.md = bool(g.get("--md"))
    args.json = bool(g.get("--json"))    # 兼容旧用法：默认就是 JSON，--json 仅强制覆盖 --md
    if args.json:
        args.md = False
    args.dry_run = bool(g.get("--dry-run"))
    args.yes = bool(g.get("--yes"))
    args.confirm_batch = bool(g.get("--confirm-batch"))
    args.compact = bool(g.get("--compact"))
    args.quiet = bool(g.get("--quiet"))
    args.full = bool(g.get("--full"))
    args.brief = bool(g.get("--brief"))
    args.fields = g.get("--fields")
    args.max_desc = int(g["--max-desc"]) if g.get("--max-desc") else 500
    args.timeout = int(g["--timeout"]) if g.get("--timeout") else None
    args.profile = g.get("--profile")
    args.as_user = g.get("--as")
    if not getattr(args, "cmd", None):
        parser.print_help()
        return EXIT_USAGE
    args.rmx_cmd = args.cmd
    # 子命令名细化（config init 等）
    for attr in ("config_cmd", "project_cmd", "issue_cmd", "time_cmd",
                 "report_cmd", "digest_cmd", "meta_cmd",
                 "prefs_cmd", "alias_cmd", "sc_cmd", "cert_cmd"):
        if getattr(args, attr, None):
            args.rmx_cmd = f"{args.cmd} {getattr(args, attr)}"
    try:
        # 个人别名解析：--project / --projects 的非数字值经 prefs 解析（prefs 自身除外）
        if getattr(args, "cmd", None) != "prefs":
            proj = getattr(args, "project", None)
            if proj is not None and not str(proj).strip().isdigit():
                args.project = resolve_project(proj, args.profile)
            projs = getattr(args, "projects", None)
            if projs:
                args.projects = ",".join(
                    str(resolve_project(p.strip(), args.profile)) if not p.strip().isdigit() else p.strip()
                    for p in projs.split(",") if p.strip())
        return args.func(args)
    except RedmineError as e:
        audit_call(args, None, "CMD", args.rmx_cmd, ok=False)
        output.emit_error(e)
        return e.exit_code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
