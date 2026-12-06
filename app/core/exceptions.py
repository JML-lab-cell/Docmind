"""统一异常处理：把内部错误翻译成稳定的 JSON 结构，前端不用猜字段。"""

import logging

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

logger = logging.getLogger("docmind.error")


class AppError(Exception):
    """业务异常基类。所有可预期的失败都继承它，交给 handler 统一转成 HTTP 响应。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "app_error",
        status_code: int = status.HTTP_400_BAD_REQUEST,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details or {}


class NotFoundError(AppError):
    def __init__(self, message: str = "资源不存在", **kwargs) -> None:
        kwargs.setdefault("code", "not_found")
        kwargs.setdefault("status_code", status.HTTP_404_NOT_FOUND)
        super().__init__(message, **kwargs)


class AuthError(AppError):
    def __init__(self, message: str = "认证失败", **kwargs) -> None:
        kwargs.setdefault("code", "unauthorized")
        kwargs.setdefault("status_code", status.HTTP_401_UNAUTHORIZED)
        super().__init__(message, **kwargs)


class ForbiddenError(AppError):
    def __init__(self, message: str = "无权访问", **kwargs) -> None:
        kwargs.setdefault("code", "forbidden")
        kwargs.setdefault("status_code", status.HTTP_403_FORBIDDEN)
        super().__init__(message, **kwargs)


class QuotaExceededError(AppError):
    def __init__(self, message: str = "今日额度已用尽", **kwargs) -> None:
        kwargs.setdefault("code", "quota_exceeded")
        kwargs.setdefault("status_code", status.HTTP_429_TOO_MANY_REQUESTS)
        super().__init__(message, **kwargs)


class UpstreamError(AppError):
    """调用大模型等外部服务失败。"""

    def __init__(self, message: str = "上游服务异常", **kwargs) -> None:
        kwargs.setdefault("code", "upstream_error")
        kwargs.setdefault("status_code", status.HTTP_502_BAD_GATEWAY)
        super().__init__(message, **kwargs)


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, **exc.details}},
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic 的 errors() 里可能带不可序列化的 ctx 对象，这里清洗一遍
        cleaned = [
            {
                "loc": ".".join(str(p) for p in err.get("loc", ())),
                "msg": err.get("msg", ""),
                "type": err.get("type", ""),
            }
            for err in exc.errors()
        ]
        # 不用 HTTP_422_UNPROCESSABLE_ENTITY 常量，Starlette 已将其标记为废弃
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "请求参数不合法",
                    "fields": cleaned,
                }
            },
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(_: Request, exc: Exception) -> JSONResponse:
        # 兜底：记录完整堆栈，但不把内部细节暴露给客户端
        logger.exception("未处理的异常: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": {"code": "internal_error", "message": "服务器内部错误"}},
        )
