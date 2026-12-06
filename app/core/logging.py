"""结构化日志：每条日志自带 request_id，方便把一次请求的全链路串起来排查。"""

import logging
import sys
from contextvars import ContextVar

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")


class RequestIdFilter(logging.Filter):
    """把当前请求的 request_id 注入到每条日志记录里。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_ctx.get()
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | req=%(request_id)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    handler.addFilter(RequestIdFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    # 压掉第三方库的噪音日志
    for noisy in ("httpx", "httpcore", "chromadb", "sentence_transformers"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # SQLAlchemy 的 echo 走自己的 logger，不受 root 级别控制。
    # 即使关掉 echo 也要压住 aiosqlite 的逐条语句日志，否则日志量会淹没业务日志。
    for sql_logger in ("sqlalchemy.engine", "aiosqlite"):
        logging.getLogger(sql_logger).setLevel(logging.WARNING)
