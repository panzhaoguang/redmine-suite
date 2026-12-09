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
SITES_DIR = "sites"          # 第一级：企业（一个 Redmine 网址 = 一个企业）
USERS_DIR = "users"          # 第二级：该企业下的用户（按 login 分目录）
# 目录结构：<home>/sites/<企业>/certs|rules.json|cache(实例级枚举)
#                  /users/<login>/{secrets.dat, cache, rules.personal.json, audit.log}

VALID_CONFIG_KEYS = {"url", "ca_bundle", "verify_tls", "default_project",
                     "default_tracker", "default_version", "default_activity",
                     # mTLS 客户端证书（路径为非敏感项，密码走保险箱/环境变量，不进 config.json）
                     "client_cert", "client_key", "client_cert_password",
                     # 服务器时区（spent_on 的默认口径）：'+08:00' / 'UTC+8' / '8'
                     "server_tz",
                     # 人的中文名/显示名，仅用于输出可读性，不参与任何判定
                     "display_name"}


def home_dir() -> Path:
    """运行时数据根目录：环境变量 > 技能目录 .local.env > 平台默认。"""
    env = os.environ.get("REDMINE_SUITE_HOME")
    if env:
        return Path(env).expanduser()
    from .localenv import configured_home
    local = configured_home()
    if local:
        return Path(local).expanduser()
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


def sites_root() -> Path:
    return home_dir() / SITES_DIR


def site_slug_of(profile: str | None = None) -> str | None:
    """当前身份所属企业的 slug（由 url 折名）；没配 url 返回 None。"""
    url = profile_url(profile or resolve_profile())
    return site_slug(url) if url else None


def site_info(slug: str | None) -> dict:
    """config.json 里 sites.<slug> 的自定义信息（如中文企业名）。"""
    if not slug:
        return {}
    node = (_load_config_file().get("sites") or {}).get(slug)
    return dict(node) if isinstance(node, dict) else {}


def set_site_info(slug: str, **fields) -> dict:
    """写企业信息；字段传 None 表示删除。未知字段原样保留。"""
    data = _load_config_file()
    sites = data.setdefault("sites", {})
    node = sites.setdefault(slug, {})
    for k, v in fields.items():
        if v is None:
            node.pop(k, None)
        else:
            node[k] = v
    if not node:
        sites.pop(slug, None)
    save_config_file(data)
    return dict(node)


def site_name(profile: str | None = None) -> str | None:
    info = site_info(site_slug_of(profile))
    name = info.get("name")
    return name.strip() if isinstance(name, str) and name.strip() else None


def site_slug(url: str | None) -> str:
    """把 Redmine 网址折成目录名：https://tsysmart.com:8080/redmine → tsysmart-com-8080-redmine。"""
    raw = (url or "").strip().lower()
    raw = raw.split("://", 1)[-1]
    raw = raw.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    slug = "".join(ch if ch.isalnum() else "-" for ch in raw)
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-")
    return slug or "_unbound"


def site_dir(url: str | None) -> Path:
    """某个企业的目录：<home>/sites/<slug>/。"""
    return sites_root() / site_slug(url)


def profile_url(profile: str) -> str | None:
    """该身份对应的 Redmine 地址：环境变量 > config.json（不读保险箱，避免路径递归）。"""
    env = os.environ.get("REDMINE_URL")
    if env and env.strip():
        return env.strip()
    cfg = (_load_config_file().get("profiles") or {}).get(profile) or {}
    url = cfg.get("url")
    return url if isinstance(url, str) and url.strip() else None


def profile_site(profile: str) -> Path:
    """该身份所属企业的目录。

    config.json 里没有 url 时（如 rules init --offline 之前），去已存在的
    sites/*/users/<profile>/ 里找；都找不到就先放到 sites/_unbound/，
    等配置补上 url 后迁移函数会把它挪到正确的企业目录。
    """
    url = profile_url(profile)
    if url:
        return site_dir(url)
    try:
        for d in sorted(sites_root().iterdir()):
            if d.name.startswith("_"):          # _unbound 是占位，不参与「找企业」
                continue
            if (d / USERS_DIR / profile).is_dir():
                return d
    except OSError:
        pass
    return sites_root() / "_unbound"


def profile_dir(profile: str) -> Path:
    """某个身份的数据目录：<home>/sites/<企业>/users/<login>/。"""
    return profile_site(profile) / USERS_DIR / profile


def profile_file(profile: str, name: str) -> Path:
    """用户私有文件的最终路径。

    迁移前 users/default 还不存在时，回落旧位置（<home>/<name>），
    保证升级瞬间老用户不因为路径变了而报「未配置」。
    """
    per = profile_dir(profile) / name
    if per.exists():
        return per
    # 兼容：2.18 的 <home>/users/<p>/、2.17 的 <home>/<file>，迁移前仍能读到
    for legacy in (home_dir() / USERS_DIR / profile / name, home_dir() / name):
        if legacy.exists():
            return legacy
    return per


def candidate_dirs(profile: str) -> list[Path]:
    """该身份实际存在的目录（含未迁移的旧位置与 _unbound），删除/搬迁时用。"""
    out: list[Path] = []
    per = profile_dir(profile)
    if per.is_dir():
        out.append(per)
    try:
        for site in sorted(sites_root().iterdir()):
            d = site / USERS_DIR / profile
            if d.is_dir() and d not in out:
                out.append(d)
    except OSError:
        pass
    legacy = home_dir() / USERS_DIR / profile
    if legacy.is_dir() and legacy not in out:
        out.append(legacy)
    return out


_MIGRATING = False


def ensure_layout(profile: str) -> Path:
    """准备「企业 → 用户」两级目录，并在首次运行时迁移旧布局。

    已配过身份、但这次传进来的名字不在册（多身份时忘了 --profile、或名字打错）
    → 只返回路径、不建目录。否则会在 sites/_unbound 或真企业目录下留一堆空身份。
    """
    global _MIGRATING
    known = _load_config_file().get("profiles", {})
    env_cfg = os.environ.get("REDMINE_URL") or os.environ.get("REDMINE_API_KEY")
    if known and profile not in known and not env_cfg:
        return profile_dir(profile)
    d = profile_dir(profile)
    home_dir().mkdir(parents=True, exist_ok=True)
    (d / CACHE_DIR).mkdir(parents=True, exist_ok=True)
    (profile_site(profile) / CERTS_DIR).mkdir(parents=True, exist_ok=True)
    (profile_site(profile) / CACHE_DIR).mkdir(parents=True, exist_ok=True)
    d.mkdir(parents=True, exist_ok=True)
    if _MIGRATING:
        return d
    try:
        from . import migrate
        _MIGRATING = True
        migrate.maybe_migrate(profile)
        migrate.adopt_unbound(profile)      # 先离线建过规则/凭据的，配好网址后搬进企业目录
    except Exception as e:      # 迁移失败不挡主流程，但必须让人知道
        print(f"警告: 数据目录迁移未完成: {e}", file=sys.stderr)
    finally:
        _MIGRATING = False
    return d


def default_profile() -> str | None:
    """config.json 里记的默认身份（给程序读的，人不用记）。

    只做「未显式指定时用谁」的兜底，不参与目录计算；改它用 `rmx config default <名字>`。
    """
    name = (_load_config_file().get("default_profile") or "").strip()
    return name or None


def resolve_profile(name: str | None = None) -> str:
    """身份解析：--profile > REDMINE_PROFILE > config.default_profile > 唯一身份 > default。

    - `--profile`：临时切换，只影响这一次命令
    - `REDMINE_PROFILE`：本次 shell 的默认（agent 切人时 export 一句即可）
    - `config.default_profile`：落盘的默认，程序启动就能读到，不依赖 shell 状态
    """
    if name and name.strip():
        return name.strip()
    env = (os.environ.get("REDMINE_PROFILE") or "").strip()
    if env:
        return env
    saved = default_profile()
    names = list(_load_config_file().get("profiles", {}).keys())
    if saved and (not names or saved in names):
        return saved
    if len(names) == 1:
        return names[0]
    return "default"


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


def _has_data(user_dir: Path) -> bool:
    """用户目录里是否有真东西（凭据 / 审计 / 个人规则 / 缓存文件）。"""
    for name in (SECRETS_FILE, AUDIT_FILE, "rules.personal.json"):
        if (user_dir / name).exists():
            return True
    cache_dir = user_dir / CACHE_DIR
    try:
        return cache_dir.is_dir() and any(cache_dir.iterdir())
    except OSError:
        return False


def list_profiles() -> list[str]:
    data = _load_config_file()
    profiles = list(data.get("profiles", {}).keys())
    # sites/*/users/<login>/ 下**有实物**（凭据/审计/缓存）的身份才算已存在；
    # 空目录只是某次不带 url 运行时的占位，不能当身份列出来。
    try:
        for site in sorted(sites_root().iterdir()):
            if site.name.startswith("_"):        # _unbound 等占位企业目录不算
                continue
            for d in sorted((site / USERS_DIR).iterdir()):
                if d.is_dir() and d.name not in profiles and _has_data(d):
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
    all_profiles = _load_config_file().get("profiles", {})
    env_only = bool(os.environ.get("REDMINE_URL") or os.environ.get("REDMINE_API_KEY"))
    if profile not in all_profiles and all_profiles and not env_only:
        # 配了身份但名字对不上：不建目录、不静默造一个空身份。
        # 提示统一由 make_client 放进错误 JSON 的 hint，避免污染 stderr。
        merged_note = True
    else:
        merged_note = False
        ensure_layout(profile)
    cfg_file = all_profiles.get(profile, {})
    sources: dict[str, str] = {}

    merged = {
        "profile": profile,
        "unconfigured": merged_note,
        "url": None,
        "api_key": None,
        "ca_bundle": None,
        "verify_tls": True,
        "client_cert": None,
        "client_key": None,
        "client_cert_password": None,
        "default_project": cfg_file.get("default_project"),
        "server_tz": cfg_file.get("server_tz"),
        "display_name": cfg_file.get("display_name"),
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
