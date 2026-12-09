# -*- coding: utf-8 -*-
"""配置与路径管理。

运行时数据目录：
  - Windows 默认 %LOCALAPPDATA%\\redmine-suite（避开 OneDrive 同步的用户目录）
  - 其他平台 ~/.redmine-suite/
  - 可用环境变量 REDMINE_SUITE_HOME 覆盖

三层优先级（高 -> 低）：环境变量 > 保险箱（secrets.dat）> config.json

身份：rmx 不决定「用谁」，只认 --profile / REDMINE_PROFILE，其余一律 default。
每个身份的私有数据放 `<home>/users/<profile>/`（凭据 / 缓存 / 证书 / 个人规则 / 审计）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

CONFIG_FILE = "config.json"
SECRETS_FILE = "secrets.dat"
CERTS_DIR = "certs"
CACHE_DIR = "cache"
AUDIT_FILE = "audit.log"
USERS_DIR = "users"          # 每个 profile 一个子目录：secrets / cache / certs / 个人规则 / 审计

VALID_CONFIG_KEYS = {"url", "ca_bundle", "verify_tls", "default_project",
                     "default_tracker", "default_version", "default_activity",
                     # mTLS 客户端证书（路径为非敏感项，密码走保险箱/环境变量，不进 config.json）
                     "client_cert", "client_key", "client_cert_password",
                     # 服务器时区（spent_on 的默认口径）：'+08:00' / 'UTC+8' / '8'
                     "server_tz"}


def home_dir() -> Path:
    """运行时数据根目录。"""
    env = os.environ.get("REDMINE_SUITE_HOME")
    if env:
        return Path(env).expanduser()
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "redmine-suite"
    return Path.home() / ".redmine-suite"


def ensure_dirs() -> Path:
    """只管根目录（放 config.json / rules.json / users/）。用户私有目录见 ensure_layout。"""
    root = home_dir()
    root.mkdir(parents=True, exist_ok=True)
    return root


def users_root() -> Path:
    return home_dir() / USERS_DIR


def profile_dir(profile: str) -> Path:
    """某个身份的数据目录：<home>/users/<profile>/。"""
    return users_root() / profile


def profile_file(profile: str, name: str) -> Path:
    """用户私有文件的最终路径。

    迁移前 users/default 还不存在时，回落旧位置（<home>/<name>），
    保证升级瞬间老用户不因为路径变了而报「未配置」。
    """
    per = profile_dir(profile) / name
    if per.exists():
        return per
    legacy = home_dir() / name
    if profile == "default" and legacy.exists():
        return legacy
    return per


_MIGRATING = False


def ensure_layout(profile: str) -> Path:
    """准备某个身份的数据目录，并在首次运行时迁移 2.17.x 的旧布局。"""
    global _MIGRATING
    d = profile_dir(profile)
    home_dir().mkdir(parents=True, exist_ok=True)
    for sub in (CERTS_DIR, CACHE_DIR):
        (d / sub).mkdir(parents=True, exist_ok=True)
    d.mkdir(parents=True, exist_ok=True)
    if _MIGRATING:
        return d
    try:
        from . import migrate
        _MIGRATING = True
        migrate.maybe_migrate(profile)
    except Exception as e:      # 迁移失败不挡主流程，但必须让人知道
        print(f"警告: 数据目录迁移未完成: {e}", file=sys.stderr)
    finally:
        _MIGRATING = False
    return d


def resolve_profile(name: str | None = None) -> str:
    """身份解析：显式 --profile > REDMINE_PROFILE > default。"""
    return (name or os.environ.get("REDMINE_PROFILE") or "default").strip() or "default"


def _load_config_file() -> dict:
    path = home_dir() / CONFIG_FILE
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"警告: config.json 解析失败: {e}", file=sys.stderr)
        return {}


def save_config_file(data: dict) -> None:
    ensure_dirs()
    path = home_dir() / CONFIG_FILE
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def list_profiles() -> list[str]:
    data = _load_config_file()
    profiles = list(data.get("profiles", {}).keys())
    # 只在 users/ 下有目录（凭据或缓存）的身份也算已存在
    try:
        for d in sorted(users_root().iterdir()):
            if d.is_dir() and d.name not in profiles:
                profiles.append(d.name)
    except OSError:
        pass
    vault_env = os.environ.get("REDMINE_PROFILE")
    if vault_env and vault_env not in profiles:
        profiles.append(vault_env)
    return profiles or ["default"]


def load_profile(name: str | None = None) -> dict:
    """加载某 profile 的合并配置。返回 {url, api_key, ca_bundle, verify_tls, profile, sources}。

    身份解析：--profile > REDMINE_PROFILE > default（不存默认身份，由 agent 决定）。
    优先级：环境变量 > secrets.dat 保险箱 > config.json。
    """
    from . import secrets as sec

    profile = resolve_profile(name)
    ensure_layout(profile)
    cfg_file = _load_config_file().get("profiles", {}).get(profile, {})
    sources: dict[str, str] = {}

    merged = {
        "profile": profile,
        "url": None,
        "api_key": None,
        "ca_bundle": None,
        "verify_tls": True,
        "client_cert": None,
        "client_key": None,
        "client_cert_password": None,
        "default_project": cfg_file.get("default_project"),
        "server_tz": cfg_file.get("server_tz"),
    }

    # layer3: config.json（最低）。注意：client_cert_password 属敏感项，
    # 只允许走保险箱（layer2）或环境变量（layer1），绝不从 config.json 明文读取。
    for k in ("url", "ca_bundle", "verify_tls", "client_cert", "client_key", "server_tz"):
        if k in cfg_file:
            merged[k] = cfg_file[k]
            sources[k] = "file"
    if "verify_tls" not in sources:
        sources["verify_tls"] = "default"

    # layer2: 保险箱
    try:
        vault = sec.load_credential(profile)
    except Exception as e:
        print(f"警告: 凭据解密失败: {e}", file=sys.stderr)
        vault = None
    if vault:
        if vault.get("url") and not merged["url"]:
            merged["url"] = vault["url"]
            sources["url"] = "vault"
        if vault.get("api_key"):
            merged["api_key"] = vault["api_key"]
            sources["api_key"] = "vault"
        if vault.get("client_cert_password"):
            merged["client_cert_password"] = vault["client_cert_password"]
            sources["client_cert_password"] = "vault"

    # layer1: 环境变量（最高）
    env_map = {"url": "REDMINE_URL", "api_key": "REDMINE_API_KEY",
               "ca_bundle": "REDMINE_CA_BUNDLE",
               "client_cert": "REDMINE_CLIENT_CERT",
               "client_key": "REDMINE_CLIENT_KEY",
               "client_cert_password": "REDMINE_CLIENT_CERT_PASSWORD"}
    for k, env in env_map.items():
        v = os.environ.get(env)
        if v:
            merged[k] = v
            sources[k] = "env"

    # 规范化
    if merged["url"]:
        merged["url"] = merged["url"].rstrip("/")
        if merged["url"].startswith("http://"):
            merged["verify_tls"] = False  # 明文 http 无 TLS 可校验
            sources["verify_tls"] = "http-no-tls"
    return {"config": merged, "sources": sources}


def validate_profile(cfg: dict, need_key: bool = True) -> list[str]:
    """校验 profile 配置，返回问题清单（不抛异常，供 doctor 使用）。"""
    problems = []
    if not cfg.get("url"):
        problems.append("未配置 Redmine 地址（url）。运行 config init 或设置 REDMINE_URL。")
    elif not cfg["url"].startswith(("http://", "https://")):
        problems.append(f"url 缺少协议头: {cfg['url']}")
    if need_key and not cfg.get("api_key"):
        problems.append("未配置 API Key。运行 config init --api-key-stdin 或设置 REDMINE_API_KEY。")
    ca = cfg.get("ca_bundle")
    if ca:
        p = Path(ca).expanduser()
        if not p.exists():
            problems.append(f"ca_bundle 文件不存在: {ca}")
        elif not os.access(p, os.R_OK):
            problems.append(f"ca_bundle 文件无读取权限: {ca}")
    tz = cfg.get("server_tz")
    if tz:
        from lib import tz as tzlib
        if tzlib.parse_offset(tz) is None:
            problems.append(f"server_tz 无法解析: {tz}（示例：+08:00 / UTC+8 / 8）")
    if cfg.get("verify_tls") is False and (cfg.get("url") or "").startswith("https://"):
        problems.append("TLS 校验已关闭（verify_tls=false），存在中间人风险，建议尽快恢复。")
    # mTLS 客户端证书
    cc = cfg.get("client_cert")
    if cc:
        p = Path(cc).expanduser()
        if not p.exists():
            problems.append(f"client_cert 文件不存在: {cc}")
        elif not os.access(p, os.R_OK):
            problems.append(f"client_cert 文件无读取权限: {cc}")
        ck = cfg.get("client_key")
        if ck:
            kp = Path(ck).expanduser()
            if not kp.exists():
                problems.append(f"client_key 文件不存在: {ck}")
            elif not os.access(kp, os.R_OK):
                problems.append(f"client_key 文件无读取权限: {ck}")
            elif (kp.stat().st_mode & 0o077) != 0:
                problems.append(f"client_key 私钥文件权限过宽（建议 0600）: {ck}")
    return problems
