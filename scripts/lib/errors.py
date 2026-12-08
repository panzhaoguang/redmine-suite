# -*- coding: utf-8 -*-
"""统一错误码与 RedmineClientException。"""
from __future__ import annotations

# 退出码约定
EXIT_OK = 0
EXIT_GENERIC = 1
EXIT_USAGE = 2        # 参数/用法错误
EXIT_AUTH = 3         # 认证失败（401 / 无凭据 / 解密失败）
EXIT_NET = 4          # 网络 / DNS / TLS
EXIT_FORBIDDEN = 5    # 权限不足且无降级路径（403/404）
EXIT_INVALID = 6      # 服务端 422 校验错误
EXIT_CONFIRM = 10     # 写操作需要确认（非 TTY 且无 --yes）

ERROR_HINTS = {
    401: "认证失败：API Key 无效或已过期。运行 config test 或重新 config init。",
    403: "权限不足：该账号无权访问此资源。若为 /users.json /roles.json /groups.json，普通成员必然 403，请改用对应的降级命令。",
    404: "资源不存在：确认 ID 是否正确、是否有该项目权限。",
    406: "Redmine 可能未启用 REST API（管理 → 配置 → API → 勾选“启用 REST web service”）。",
    412: "目标用户不存在或未激活（常见于 X-Redmine-Switch-User 代查）。",
    422: "服务端校验失败，errors 数组里是具体原因。",
}


class RedmineError(Exception):
    """带结构化信息的错误，rmx.py 捕获后按契约输出。"""

    def __init__(self, code: str, message: str, status: int | None = None,
                 hint: str | None = None, exit_code: int = EXIT_GENERIC,
                 errors: list | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.hint = hint
        self.exit_code = exit_code
        self.errors = errors or []

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.status is not None:
            d["status"] = self.status
        if self.errors:
            d["errors"] = self.errors
        if self.hint:
            d["hint"] = self.hint
        return d


def http_error(status: int, body: str, endpoint: str = "") -> RedmineError:
    """把 HTTP 错误归类为 RedmineError。"""
    errors: list = []
    if status == 422:
        import json
        try:
            data = json.loads(body)
            if isinstance(data, dict) and isinstance(data.get("errors"), list):
                errors = data["errors"]
        except Exception:
            pass
    code_map = {
        401: "AUTH_FAILED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
        406: "API_DISABLED", 412: "SWITCH_USER_FAILED", 422: "VALIDATION_FAILED",
    }
    hint = ERROR_HINTS.get(status)
    if status == 422 and errors:
        message = "服务端校验失败：" + "；".join(str(e) for e in errors)
    elif status == 404 and endpoint:
        message = f"{endpoint} 不存在或无权访问"
    else:
        message = f"HTTP {status}" + (f"（{endpoint}）" if endpoint else "")
    exit_code = {
        401: EXIT_AUTH, 403: EXIT_FORBIDDEN, 404: EXIT_FORBIDDEN,
        406: EXIT_AUTH, 412: EXIT_FORBIDDEN, 422: EXIT_INVALID,
    }.get(status, EXIT_GENERIC)
    return RedmineError(code_map.get(status, f"HTTP_{status}"), message,
                        status=status, hint=hint, exit_code=exit_code, errors=errors)
