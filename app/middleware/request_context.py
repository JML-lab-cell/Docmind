"""请求上下文中间件：生成 request_id、注入日志上下文、记录耗时。"""

import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.logging import request_id_ctx


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        # 优先复用网关/负载均衡传下来的 trace id，方便跨服务串联
        req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        token = request_id_ctx.set(req_id)
        request.state.request_id = req_id

        start = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            # 无论成功失败都要复位，否则 ContextVar 会泄漏到别的请求
            request_id_ctx.reset(token)

        elapsed_ms = (time.perf_counter() - start) * 1000
        response.headers["X-Request-ID"] = req_id
        response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.1f}"
        return response
