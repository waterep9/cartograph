"""领域错误：统一的 HTTP 语义边界。

服务层只抛这些错误，API 层负责映射状态码 —— 避免 sqlite3.IntegrityError 之类
的存储细节泄漏到 HTTP 响应里。
"""

from __future__ import annotations


class CartographError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str, **detail) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail

    def as_dict(self) -> dict:
        body = {"error": self.code, "message": self.message}
        if self.detail:
            body["detail"] = self.detail
        return body


class NotFound(CartographError):
    status = 404
    code = "not_found"


class Conflict(CartographError):
    status = 409
    code = "conflict"


class Forbidden(CartographError):
    status = 403
    code = "forbidden"


class Unauthorized(CartographError):
    status = 401
    code = "unauthorized"


class RateLimited(CartographError):
    status = 429
    code = "rate_limited"


class Invalid(CartographError):
    status = 422
    code = "invalid"


class PayloadTooLarge(CartographError):
    status = 413
    code = "payload_too_large"
