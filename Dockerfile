# syntax=docker/dockerfile:1

# ============================================================
# 第一阶段：装依赖
# 单独一个阶段是为了让依赖层能被缓存 —— 以后只改业务代码时，
# 不会重新下载几个 GB 的依赖，构建从十分钟降到几十秒。
# ============================================================
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

# 依赖装进独立虚拟环境，最终镜像只拷这一个目录，不带构建期的中间产物
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# PyTorch 默认装 GPU 版（2GB+），这里强制装 CPU 版（约 190MB）。
# 推理全在 CPU 上跑，GPU 版纯属浪费镜像体积和下载时间。
# 国内网络访问 pytorch.org 慢的话，可以传 --build-arg TORCH_INDEX_URL=镜像地址
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
RUN pip install --index-url "$TORCH_INDEX_URL" torch

# 只先拷依赖声明文件（外加一个空的 app 包让 hatchling 能构建），
# 这样改业务代码不会让这一层缓存失效。
COPY pyproject.toml README.md ./
COPY app/__init__.py ./app/__init__.py
RUN pip install ".[embeddings]"

# ============================================================
# 第二阶段：运行时
# 只带虚拟环境 + 业务代码，不含编译器、pip 缓存等构建期产物
# ============================================================
FROM python:3.12-slim AS runtime

# embedding 模型名与下载源做成构建参数：
# - 国内构建默认走 hf-mirror 镜像站
# - GitHub Actions 的机器在海外，用官方源更快（CI 里会传这个参数）
ARG EMBEDDING_MODEL=BAAI/bge-small-zh-v1.5
ARG HF_ENDPOINT=https://hf-mirror.com

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HF_ENDPOINT=${HF_ENDPOINT} \
    HF_HUB_DISABLE_SYMLINKS_WARNING=1 \
    HF_HOME=/opt/hf-cache

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./alembic.ini
COPY pyproject.toml README.md ./

# 不用 root 跑服务：万一应用被攻破，影响面更小
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data /opt/hf-cache \
    && chown -R appuser:appuser /app /opt/hf-cache

USER appuser

# 把 embedding 模型预先下载进镜像（约 100MB）。
# 好处是容器启动即可用，不依赖运行时网络，也不会因为网络问题卡在第一次提问。
# 代价是镜像更大、构建更慢。
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('${EMBEDDING_MODEL}')"

EXPOSE 8000

# 健康检查走 /health：它刻意不碰数据库和 Redis，
# 所以容器「活着」和「依赖可用」是两件事，后者由编排层的 depends_on 负责。
# slim 镜像里没有 curl，用 Python 标准库发请求。
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status == 200 else 1)"

# 单进程启动：embedding 模型每个进程要占几百 MB 内存，
# 多 worker 部署时应该改成 Chroma Server + 多容器，而不是单机多进程。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
