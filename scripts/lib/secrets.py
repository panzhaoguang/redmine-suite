# -*- coding: utf-8 -*-
"""凭据保险箱：Windows DPAPI / macOS Keychain / Linux 0600 文件，三后端自动选择。

安全边界说明（诚实版）：
  - Windows: DPAPI 绑定当前 Windows 账号，换账号/重装系统无法解密。entropy 为硬编码
    常量，属于混淆而非加密增强，不要把它当加密层。
  - macOS: 走 Keychain（security CLI），密钥实际存 Keychain，credentials 文件仅占位。
  - Linux: 明文 JSON + 0600 权限兜底，首次落盘显式告警。

API Key 只允许两条入口：config init --api-key-stdin（管道读）或环境变量。
argparse 中永不定义 --api-key 类参数。
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

from . import config

ENTROPY = b"rmx-suite-v1"
SERVICE = "redmine-suite"
_ALG_DPAPI = "dpapi-v1"
_ALG_KEYCHAIN = "keychain-v1"
_ALG_FILE = "plain-file-v1"

_CRYPTPROTECT_UI_FORBIDDEN = 0x1


def backend_name() -> str:
    if os.name == "nt" and "windll" in dir(__import__("ctypes")):
        return "dpapi"
    if sys.platform == "darwin":
        return "keychain"
    return "file"


def _vault_path(profile: str = "default") -> Path:
    """每个身份一个保险箱：<home>/users/<profile>/secrets.dat（迁移前回落旧位置）。"""
    return config.profile_file(profile, config.SECRETS_FILE)


def _read_vault(profile: str = "default") -> dict:
    path = _vault_path(profile)
    if not path.exists():
        return {"profiles": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"profiles": {}}


def _write_vault(data: dict, profile: str = "default") -> None:
    config.ensure_layout(profile)
    path = _vault_path(profile)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------- Windows DPAPI

def _dpapi_protect(data: bytes) -> str:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    entropy_buf = ctypes.create_string_buffer(ENTROPY, len(ENTROPY))
    entropy = DATA_BLOB(len(ENTROPY), ctypes.cast(entropy_buf, ctypes.POINTER(ctypes.c_char)))
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, ctypes.byref(entropy), None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise OSError("CryptProtectData 失败（Windows DPAPI）")
    try:
        raw = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return base64.b64encode(raw).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(blob_b64: str) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    raw = base64.b64decode(blob_b64)
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    entropy_buf = ctypes.create_string_buffer(ENTROPY, len(ENTROPY))
    entropy = DATA_BLOB(len(ENTROPY), ctypes.cast(entropy_buf, ctypes.POINTER(ctypes.c_char)))
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, ctypes.byref(entropy), None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise OSError("CryptUnprotectData 失败：密文可能来自其他 Windows 账号或机器")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


# ---------------------------------------------------------------- macOS Keychain

def _keychain_save(profile: str, secret: str) -> None:
    subprocess.run(
        ["security", "add-generic-password", "-a", profile, "-s", SERVICE,
         "-w", secret, "-U"], check=True, capture_output=True)


def _keychain_load(profile: str) -> str | None:
    r = subprocess.run(
        ["security", "find-generic-password", "-a", profile, "-s", SERVICE, "-w"],
        capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _keychain_delete(profile: str) -> None:
    subprocess.run(
        ["security", "delete-generic-password", "-a", profile, "-s", SERVICE],
        capture_output=True)


# ---------------------------------------------------------------- public API

def save_credential(profile: str, url: str, api_key: str,
                    client_cert_password: str | None = ...,) -> str:
    """保存凭据，返回使用的后端名。

    client_cert_password: 客户端证书私钥密码。
      - None        -> 保留保险箱中原有密码（若有）
      - ""（空串）  -> 显式清除密码
      - 非空字符串  -> 更新密码
    """
    backend = backend_name()
    old = {}
    try:
        old = load_credential(profile) or {}
    except Exception:
        old = {}
    if client_cert_password is ...:
        client_cert_password = old.get("client_cert_password")
    payload = {"url": url, "api_key": api_key}
    if client_cert_password:
        payload["client_cert_password"] = client_cert_password
    if backend == "dpapi":
        blob = _dpapi_protect(json.dumps(payload).encode("utf-8"))
        data = _read_vault(profile)
        data.setdefault("profiles", {})[profile] = {"alg": _ALG_DPAPI, "blob": blob}
        _write_vault(data, profile)
    elif backend == "keychain":
        # Keychain 存 JSON 串（含 url 和 api_key）
        _keychain_save(profile, json.dumps(payload))
        data = _read_vault(profile)
        data.setdefault("profiles", {})[profile] = {"alg": _ALG_KEYCHAIN}
        _write_vault(data, profile)
    else:  # file 回退
        print("警告: 当前平台无系统凭据库，API Key 将以明文保存在 "
              f"{_vault_path(profile)}（权限 0600）。建议改用 REDMINE_API_KEY 环境变量。",
              file=sys.stderr)
        data = _read_vault(profile)
        entry = {"alg": _ALG_FILE, "url": url, "api_key": api_key}
        if client_cert_password:
            entry["client_cert_password"] = client_cert_password
        data.setdefault("profiles", {})[profile] = entry
        _write_vault(data, profile)
    return backend


def load_credential(profile: str) -> dict | None:
    """返回 {"url":..., "api_key":..., "client_cert_password":...} 或 None。解密失败抛异常。"""
    backend = backend_name()
    data = _read_vault(profile)
    entry = data.get("profiles", {}).get(profile)
    if not entry:
        return None
    if backend == "dpapi" and entry.get("alg") == _ALG_DPAPI:
        raw = _dpapi_unprotect(entry["blob"])
        return json.loads(raw.decode("utf-8"))
    if backend == "keychain":
        secret = _keychain_load(profile)
        if secret:
            return json.loads(secret)
        # 账号换机器后 Keychain 项不存在
        return None
    if entry.get("alg") == _ALG_FILE:
        out = {"url": entry.get("url"), "api_key": entry.get("api_key")}
        if entry.get("client_cert_password"):
            out["client_cert_password"] = entry["client_cert_password"]
        return out
    # 密文算法与当前平台不匹配（如 Windows 上存了 Linux 明文后带到 mac）
    raise OSError(f"凭据条目算法 {entry.get('alg')} 与当前平台后端 {backend} 不匹配")


def rename_credential(old: str, new: str) -> bool:
    """把凭据条目从 old 改名到 new。

    文件后端：保险箱文件里 `profiles` 的键就是身份名，光搬目录不改键，
    新身份就读不到（表现为「改名后要重新 init」）。所以在搬目录之前先改键。
    keychain 后端：条目按 service 名存放，需要取值重建。
    """
    ok = False
    for d in config.candidate_dirs(old) or [config.profile_dir(old)]:
        vault = d / config.SECRETS_FILE
        if not vault.exists():
            continue
        try:
            data = json.loads(vault.read_text(encoding="utf-8"))
        except Exception:
            continue
        profiles = data.get("profiles", {})
        if old not in profiles:
            continue
        profiles[new] = profiles.pop(old)
        try:
            vault.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.chmod(vault, 0o600)
            ok = True
        except OSError:
            pass
    if backend_name() == "keychain":
        entry = None
        try:
            entry = load_credential(new) or load_credential(old)
        except Exception:
            entry = None
        if entry:
            save_credential(new, entry.get("url") or "", entry.get("api_key") or "",
                            client_cert_password=entry.get("client_cert_password"))
            remove_credential(old)
            ok = True
    return ok


def remove_credential(profile: str) -> bool:
    """删掉该身份在所有已知目录里的凭据条目。

    不能只看「当前解析出的路径」：先删 config.json 再删凭据时，url 已消失，
    路径会算到 sites/_unbound/，真凭据就留在了磁盘上。
    """
    backend = backend_name()
    existed = False
    for d in config.candidate_dirs(profile) or [config.profile_dir(profile)]:
        vault = d / config.SECRETS_FILE
        if not vault.exists():
            continue
        try:
            data = json.loads(vault.read_text(encoding="utf-8"))
        except Exception:
            continue
        profiles = data.get("profiles", {})
        if profile in profiles:
            del profiles[profile]
            try:
                vault.write_text(json.dumps(data, indent=2), encoding="utf-8")
                os.chmod(vault, 0o600)
            except OSError:
                pass
            existed = True
    if backend == "keychain":
        _keychain_delete(profile)
    return existed
