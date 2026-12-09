# -*- coding: utf-8 -*-
"""Redmine REST 客户端：SSL context、urllib 请求、自动翻页、错误归类、权限降级。

红线：
  - API Key 只走 X-Redmine-API-Key header，永不进 query/argv/日志。
  - 幂等 GET 失败重试 2 次（指数退避）；写方法不重试。
"""
from __future__ import annotations

import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.error import HTTPError, URLError

from .errors import RedmineError, http_error, EXIT_AUTH, EXIT_NET

PAGE_LIMIT = 100          # Redmine 上限
DEFAULT_TIMEOUT = 30
GET_RETRIES = 2
MAX_PAGES = 50            # 自动翻页硬顶 = 5000 条


class RedmineClient:
    def __init__(self, cfg: dict):
        self.base_url = cfg["url"].rstrip("/")
        self.api_key = cfg["api_key"]
        self.profile = cfg.get("profile", "default")
        self.verify_tls = cfg.get("verify_tls", True)
        self.ca_bundle = cfg.get("ca_bundle")
        self.client_cert = cfg.get("client_cert")
        self.client_key = cfg.get("client_key")
        self.client_cert_password = cfg.get("client_cert_password")
        self._ctx = None
        self._switch_user = None   # X-Redmine-Switch-User（仅管理员生效）

    # ---------------------------------------------------------------- TLS

    def _ssl_context(self) -> ssl.SSLContext:
        if self._ctx is not None:
            return self._ctx
        if self.verify_tls is False:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        elif self.ca_bundle:
            ctx = ssl.create_default_context(cafile=self.ca_bundle)
        else:
            ctx = ssl.create_default_context()
        # mTLS：配置了客户端证书则加载证书链（证书+私钥可同文件，client_key 可选）
        if self.client_cert:
            try:
                ctx.load_cert_chain(
                    certfile=self.client_cert,
                    keyfile=self.client_key,
                    password=(lambda: self.client_cert_password)
                    if self.client_cert_password else None)
            except (ssl.SSLError, OSError, ValueError) as e:
                raise RedmineError(
                    "CLIENT_CERT_LOAD_FAILED",
                    f"客户端证书加载失败: {e}",
                    hint="确认 PEM 同时含证书与 PRIVATE KEY（PKCS#8/RSA，非 PKCS#12）："
                        "用 rmx cert from-p12 <xxx.p12> 一次性转换；"
                        "加密私钥需提供密码（config update --client-cert-pass-stdin）。"
                        "见 references/ca-and-tls.md",
                    exit_code=EXIT_NET) from e
        self._ctx = ctx
        return ctx

    # ---------------------------------------------------------------- 基础请求

    def request(self, method: str, path: str, params: dict | None = None,
                body: dict | None = None, raw_body: bytes | None = None,
                retry: bool | None = None) -> dict | list | None:
        """执行一次请求。4xx/5xx 抛 RedmineError；返回解析后的 JSON 或 None(204)。"""
        # 路径里的中文/空格必须先百分号编码，否则 urllib 抛 UnicodeEncodeError
        # （项目名、版本名、wiki 标题都可能带中文）
        if any(ord(ch) > 126 for ch in path) or " " in path:
            path = urllib.parse.quote(path, safe="/%?&=+:,")
        url = path if path.startswith(("http://", "https://")) else self.base_url + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        headers = {
            "X-Redmine-API-Key": self.api_key,
            "Accept": "application/json",
        }
        if self._switch_user:
            headers["X-Redmine-Switch-User"] = self._switch_user
        data = None
        if raw_body is not None:
            headers["Content-Type"] = "application/octet-stream"
            data = raw_body
        elif body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")

        if retry is None:
            retry = method.upper() == "GET"

        attempts = 1 + (GET_RETRIES if retry else 0)
        last_err: Exception | None = None
        for i in range(attempts):
            try:
                req = urllib.request.Request(url, data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=getattr(self, "timeout", DEFAULT_TIMEOUT),
                                            context=self._ssl_context()) as resp:
                    payload = resp.read()
                    if resp.status == 204 or not payload:
                        return None
                    ctype = resp.headers.get("Content-Type", "")
                    if "json" not in ctype:
                        return {"_raw": payload.decode("utf-8", "replace"),
                                "_content_type": ctype}
                    return json.loads(payload.decode("utf-8"))
            except HTTPError as e:
                body_text = ""
                try:
                    body_text = e.read().decode("utf-8", "replace")
                except Exception:
                    pass
                # 5xx 且是 GET：重试
                if 500 <= e.code < 600 and method.upper() == "GET" and i < attempts - 1:
                    last_err = e
                    time.sleep(1.0 * (2 ** i))
                    continue
                # nginx/网关强制 mTLS：不带客户端证书一律 400
                if e.code == 400 and "No required SSL certificate" in body_text:
                    raise RedmineError(
                        "MTLS_CLIENT_CERT_REQUIRED",
                        "服务器要求双向 TLS（mTLS）客户端证书: "
                        + body_text.strip().split("\n")[0][:200],
                        hint="该站点前置网关强制 mTLS。一步配置: "
                             "rmx mtls <user.p12> --yes（自动转换并挂载）；"
                             "或分步: rmx cert from-p12 <user.p12> 后 "
                             "rmx config update --client-cert <PEM路径>。"
                             "见 references/ca-and-tls.md 的 mTLS 章节",
                        status=400, exit_code=EXIT_AUTH) from None
                raise http_error(e.code, body_text, path) from None
            except (URLError, socket.timeout, ConnectionError, OSError) as e:
                reason = getattr(e, "reason", e)
                if i < attempts - 1 and method.upper() == "GET":
                    last_err = e
                    time.sleep(1.0 * (2 ** i))
                    continue
                raise RedmineError(
                    "NETWORK_ERROR",
                    f"无法连接 {self.base_url}: {reason}",
                    hint="检查网络/DNS；若为自签证书报 SSL 错误，配置 ca_bundle（见 references/ca-and-tls.md）。"
                         "切勿直接关闭 TLS 校验。",
                    exit_code=4) from None
        raise RedmineError("NETWORK_ERROR", f"请求失败（重试 {attempts} 次）: {last_err}",
                           exit_code=4)

    def get(self, path: str, params: dict | None = None) -> dict | list | None:
        return self.request("GET", path, params=params)

    def get_all(self, path: str, params: dict | None = None,
                max_pages: int = MAX_PAGES) -> tuple[list, dict]:
        """自动翻页拉全量，返回 (items, meta)。

        兼容 6.0.0/6.0.1 的 /projects.json 忽略 offset/limit 的行为：
        用「空页」终止，不盲信 total_count。
        """
        p = dict(params or {})
        p.setdefault("limit", PAGE_LIMIT)
        p["sort"] = f"id,{p.get('sort', '')}" if p.get("sort") else "id"
        p["sort"] = p["sort"].rstrip(",")

        items: list = []
        offset = 0
        total = None
        key = None
        for _ in range(max_pages):
            p["offset"] = offset
            data = self.get(path, p)
            if not isinstance(data, dict):
                break
            # 找到集合字段名（issues/projects/time_entries/...）
            if key is None:
                for k, v in data.items():
                    if isinstance(v, list) and k not in ("custom_fields",):
                        key = k
                        break
            if key is None:
                return [], {"raw": data}
            batch = data[key]
            items.extend(batch)
            total = data.get("total_count")
            if not batch:  # 空页终止（防 total_count 不可信）
                break
            if total is not None and len(items) >= total:
                break
            if len(batch) < p["limit"]:  # 不满页即到尾
                break
            offset += p["limit"]
        meta = {"total": total, "returned": len(items), "endpoint": path,
                "pages_fetched": (offset // PAGE_LIMIT) + 1}
        return items, meta

    # ---------------------------------------------------------------- 附件

    def download(self, url: str, dest, chunk: int = 65536) -> int:
        """按 content_url 下载二进制，带同一个 API Key。返回字节数。"""
        req = urllib.request.Request(url, headers={"X-Redmine-API-Key": self.api_key})
        written = 0
        with urllib.request.urlopen(req, timeout=getattr(self, "timeout", DEFAULT_TIMEOUT),
                                    context=self._ssl_context()) as resp, open(dest, "wb") as fh:
            while True:
                buf = resp.read(chunk)
                if not buf:
                    break
                fh.write(buf)
                written += len(buf)
        return written

    def upload(self, file_path: str, filename: str | None = None,
               content_type: str = "application/octet-stream") -> dict:
        """POST /uploads.json：先传文件拿 token，再由调用方关联到 issue/wiki。"""
        with open(file_path, "rb") as fh:
            raw = fh.read()
        headers = {
            "X-Redmine-API-Key": self.api_key,
            "Content-Type": content_type,
            "Accept": "application/json",
        }
        url = self.base_url + "/uploads.json"
        req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=getattr(self, "timeout", DEFAULT_TIMEOUT),
                                        context=self._ssl_context()) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            raise http_error(e.code, body, "/uploads.json") from None
        upload = (payload or {}).get("upload") or {}
        upload.setdefault("filename", filename or os.path.basename(file_path))
        return upload

    # ---------------------------------------------------------------- 探测/降级

    def set_switch_user(self, login: str | None) -> None:
        self._switch_user = login

    def whoami(self) -> dict:
        data = self.get("/users/current.json", {"include": "memberships"})
        return (data or {}).get("user", {})

    def probe_users_permission(self) -> str:
        """探测 /users.json 权限：'admin' | 'denied' | 'error'。"""
        try:
            self.get("/users.json", {"limit": 1})
            return "admin"
        except RedmineError as e:
            if e.status == 403:
                return "denied"
            if e.status in (401,):
                raise
            return "error"

    def detect_version(self) -> str | None:
        """版本探测：先试 /admin/info.json（管理员），失败回退首页 footer。"""
        try:
            data = self.get("/admin/info.json")
            if isinstance(data, dict) and data.get("redmine", {}).get("version"):
                return data["redmine"]["version"]
        except RedmineError:
            pass
        try:
            html = self.get("/")
            if isinstance(html, dict) and "_raw" in html:
                import re
                # 匹配 "Powered by <a>Redmine</a> 6.0.5" 或 "Powered by Redmine 6.0.5"
                m = re.search(r"Powered by[\s\S]{0,80}?(\d+\.\d+(?:\.\d+)?)", html["_raw"])
                if m:
                    return m.group(1)
        except RedmineError:
            pass
        return None
