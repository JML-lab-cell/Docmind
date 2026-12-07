# DocMind — 基于 FastAPI 的 RAG 知识库问答服务

[![CI](https://github.com/JML-lab-cell/docmind/actions/workflows/ci.yml/badge.svg)](https://github.com/JML-lab-cell/docmind/actions/workflows/ci.yml)

上传文档 → 自动解析切片向量化 → 用自然语言提问 → 流式返回带引用来源的答案。

一个面向简历的完整后端项目：全链路异步、向量检索、SSE 流式响应、语义缓存、token 计费与限流。

## 核心特性

| 能力 | 实现要点 |
|---|---|
| **全链路异步** | SQLAlchemy 2.0 async + aiosqlite；CPU 密集的解析/向量化丢进线程池，不阻塞事件循环 |
| **文档入库流水线** | 上传即返回 202，后台任务处理；进程级信号量 + Redis 分布式锁防止重复处理和 CPU 打满 |
| **语义切片** | 优先段落边界 → 句末标点 → 字符硬切，保留 overlap 维持跨片上下文 |
| **向量检索** | ChromaDB 持久化，每用户独立 collection；相似度阈值过滤低相关片段，从源头抑制幻觉 |
| **SSE 流式问答** | 首帧先发引用来源，再逐 token 推送；客户端断开时立即中止生成，不浪费 token |
| **语义缓存** | 把问题向量化，命中相似历史问题（余弦 ≥ 0.93）直接复用答案，省掉大模型调用 |
| **token 计费** | 本地 tiktoken 估算 + Redis 按日计数，超额在入口拦截；每次问答落库用量记录 |
| **滑动窗口限流** | Redis ZSET + MULTI/EXEC 事务原子实现，避免固定窗口的边界双倍流量问题；被拒请求不计入窗口，防止持续限流导致永久封禁 |
| **内容级去重** | 文件 SHA-256 + 数据库唯一索引兜底，并发上传同一文件不会重复向量化 |

## 快速开始

```bash
# 1. 创建环境
conda create -n fastapi-rag python=3.12 -y
conda activate fastapi-rag

# 2. 安装依赖（torch 装 CPU 版，省 2GB）
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -e ".[embeddings,dev]"

# 3. 配置
cp .env.example .env
# 编辑 .env，填入 DOCMIND_LLM_API_KEY（DeepSeek / 通义千问 / OpenAI 均可）

# 4. 启动
uvicorn app.main:app --reload
```

打开 http://127.0.0.1:8000/docs 查看交互式 API 文档。

零外部依赖即可启动：默认用 SQLite + fakeredis（Redis 的纯 Python 实现），
接口行为与真实中间件一致，生产环境改 `.env` 里的两行 URL 即可切换到 PostgreSQL + Redis。

### Docker 一键启动

```bash
cp .env.example .env      # 填入 DOCMIND_LLM_API_KEY
docker compose up -d
```

打开 http://127.0.0.1:8000/docs 。

编排里一共四个服务：

| 服务 | 作用 | 关键点 |
|---|---|---|
| **migrate** | 一次性任务，跑 `alembic upgrade head` 后退出 | 迁移不由应用自己执行，避免多实例并发改表结构 |
| **app** | FastAPI 应用 | 等 migrate 成功退出、Redis / Chroma 健康后才启动 |
| **redis** | 限流、语义缓存、分布式锁、token 配额 | 多实例部署必须用真 Redis，fakeredis 的状态在进程间不共享 |
| **chroma** | 向量库 Server 模式 | 嵌入式 Chroma 底层是 SQLite，多进程并发读写会失败 |

镜像采用多阶段构建：依赖装在 builder 阶段的虚拟环境里，运行时镜像只拷虚拟环境和业务代码。
PyTorch 强制装 CPU 版（省 2GB），embedding 模型在构建期预下载进镜像，所以容器启动即可用、不依赖运行时网络。
服务以非 root 用户（uid 10001）运行，数据库和上传文件通过 `./data` 挂载到宿主机，重建容器不丢数据。

想验证编排文件本身是否正确（不真的启动服务）：

```bash
docker compose config --quiet
```

## 接口一览

```
POST   /api/v1/auth/register              注册
POST   /api/v1/auth/login                 登录，返回 JWT
GET    /api/v1/auth/me                    当前用户

POST   /api/v1/documents                  上传文档（返回 202，后台处理）
GET    /api/v1/documents                  文档列表
GET    /api/v1/documents/{id}/status      查询处理进度
DELETE /api/v1/documents/{id}             删除（向量 + 文件 + 记录）

POST   /api/v1/chat/query                 知识库问答（支持 SSE 流式）
GET    /api/v1/chat/chunks/{id}           按引用查原文片段

GET    /api/v1/usage/today                今日额度使用情况
GET    /api/v1/usage/stats                近 N 天用量趋势
```

### 调用示例

```bash
# 注册登录
TOKEN=$(curl -s -X POST localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"demo@example.com","password":"test1234"}' | jq -r .access_token)

# 上传文档
curl -X POST localhost:8000/api/v1/documents \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@./notes.md"

# 流式提问
curl -N -X POST localhost:8000/api/v1/chat/query \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"question":"文档里提到的核心流程是什么？","stream":true}'
```

流式响应的事件序列：

```
event: meta    → 引用来源列表（前端可立即渲染）
event: token   → 文本增量（多次）
event: done    → token 用量、首字延迟、总耗时
event: error   → 中途出错（仅异常时出现）
```

## 项目结构

```
app/
├── main.py              应用装配：中间件、路由、生命周期
├── core/                配置、数据库、Redis、鉴权、异常、日志、启动迁移
├── middleware/          请求上下文（request_id）、滑动窗口限流
├── models/              ORM 模型：User / Document / Chunk / UsageLog
├── schemas/             Pydantic 请求响应模型
├── services/            业务逻辑：解析、切片、向量化、检索、LLM、缓存、额度
└── api/v1/              路由层
migrations/              Alembic 迁移脚本（4 表 9 索引）
tests/                   pytest 测试（52 个用例）
bench/                   异步压测脚本
Dockerfile               多阶段构建：CPU 版 torch、embedding 模型预置、非 root 运行
docker-compose.yml       app + migrate + redis + chroma 四个服务
```

## 性能

压测环境 16 核 / 并发 20 / 每场景 400 请求，大模型使用 stub 模式（详见 [BENCHMARK.md](./BENCHMARK.md)）：

| 场景 | 单进程 QPS | 4 进程 QPS | 4 进程 P99 |
|---|---:|---:|---:|
| 流式问答（关缓存） | 32.5 | 86.2 | 400ms |
| 流式问答（开缓存） | - | **108.9** | 270ms |
| 文档列表 | 216.0 | 667.8 | 50ms |

水平扩展 2.65 倍。压测过程中定位并修复了 4 个性能问题和 1 个隐藏 bug（限流器因 fakeredis 不支持 `evalsha` 而从未生效），
详见 [BENCHMARK.md](./BENCHMARK.md) 的「优化记录」与「瓶颈分析」。

## 几个值得在面试里讲的决策

**1. 为什么向量库只存 id，原文回 SQL 取？**
向量库的 metadata 不适合存大文本，会拖慢检索、增加内存。命中 vector_id 后一次 IN 查询取回原文，
同时在 SQL 层再过滤一次 `user_id` —— 即使向量库的 collection 隔离出问题，也拿不到别人的内容（纵深防御）。

**2. 为什么上传接口返回 202 而不是 200？**
解析和向量化要几秒到几十秒，同步返回会让请求超时、连接堆积。改成"立即返回 + 后台处理 + 轮询状态"，
失败原因落库到 `error_message`，前端可以展示具体错误而不是一直转圈。

**3. 为什么相似度阈值这么重要？**
RAG 的幻觉主要来自"拿无关上下文硬凑答案"。低于 0.35 的片段直接丢弃，
宁可让模型回答"知识库中没有找到相关信息"。

**4. 语义缓存为什么能省钱？**
大模型调用是成本大头。把问题向量化后在缓存里找余弦相似度 ≥ 0.93 的历史问题，
命中就直接回放答案。实测高频问答场景下缓存命中率能到 30% 以上。

**5. 删除文档时顺序为什么有讲究？**
先删向量再删 SQL。反过来的话，一旦中间失败就会出现"SQL 里没了但向量还在"的孤儿数据，
检索时会命中已删除的内容。

## 数据库迁移

表结构由 Alembic 管理，**不再用 `create_all` 自动建表**。

```bash
alembic upgrade head          # 升级到最新（全新库会建出全部表）
alembic downgrade -1          # 回退一个版本
alembic current               # 看当前版本
alembic history               # 看迁移历史
alembic revision --autogenerate -m "描述改动"   # 改了 app/models/ 后生成迁移
```

### 行为约定

| 环境 | 启动时行为 |
|---|---|
| **dev** | 自动升级到最新版本 —— clone 下来直接 `uvicorn app.main:app` 就能跑 |
| **prod** | 只校验版本，落后时打 WARNING，**绝不改动结构**。迁移由发布流程显式执行 |

为什么生产不自动迁移：多实例同时启动会并发改表结构；而且「应用自己改数据库」意味着回滚代码时数据库回不去。

### 已有数据库如何接入

如果你的库是早期版本用 `create_all` 建的（表结构已存在但没有版本记录），用 `stamp` 标记即可 —— 它只写版本号，不动任何结构：

```bash
alembic stamp head
```

接入前建议先确认结构一致：`alembic check` 应输出 `No new upgrade operations detected`。

### 改了模型之后

```bash
alembic revision --autogenerate -m "给用户加 last_login_at 字段"
alembic upgrade head
```

生成的迁移文件**必须人工检查一遍**再提交 —— autogenerate 猜不出字段重命名（它会当成「删旧列 + 加新列」，导致数据丢失），也判断不了某个唯一索引该不该加。

`tests/test_migrations.py` 会锁住模型与迁移的一致性：改了 `app/models/` 却忘了生成迁移，测试直接失败。

## 测试

```bash
pytest -q                      # 52 个用例，约 10 秒
ruff check app tests bench migrations    # 代码规范
ruff format --check app tests bench migrations   # 格式统一
```

测试不依赖真实 embedding 模型（加载要几十秒），用内存版假向量库验证检索逻辑，
因此可以放进 CI 快速跑。

## CI

每次 push 或提 PR，GitHub Actions 自动在干净环境跑四件事：

| job | 做什么 | 为什么 |
|---|---|---|
| **lint** | `ruff check` + `ruff format --check` | 挡住未使用的 import、变量遮蔽、格式不统一 |
| **test** | 在 Python 3.12 / 3.13 两个版本上装依赖、跑全部用例 | 3.13 用来提前发现新版本兼容问题 |
| **migration** | 空库 `upgrade head` → `alembic check` → `downgrade base` | pytest 用的是内存库，覆盖不到「从零迁移」和「可回滚」 |
| **docker** | `docker build` → 镜像内导入应用并校验接口数 → `docker compose config` | 只 build 成功不够，镜像里可能缺文件、缺权限、编排文件可能写错 |

CI 装依赖只走 `requirements-ci.txt` + `pip install -e . --no-deps`，
故意跳过 chromadb / sentence-transformers / torch——测试里这些都用 Fake 实现替代了，
跳过能省 200MB+ 下载和两三分钟构建时间。依赖清单里有每一项为什么需要的注释。

本地复现 CI 环境：

```bash
python -m venv .venv-ci
.venv-ci/Scripts/pip install -r requirements-ci.txt
.venv-ci/Scripts/pip install -e . --no-deps
DOCMIND_LLM_STUB=true .venv-ci/Scripts/pytest -q
```

## 待补齐

- [x] 压测报告（QPS / P99 / TTFT）—— 见 [BENCHMARK.md](./BENCHMARK.md)
- [x] Chroma Server 模式（多进程部署必需）
- [x] GitHub Actions CI
- [x] Alembic 数据库迁移
- [x] Docker Compose 一键启动
- [ ] embedding 请求级批处理（预计单进程吞吐再提升数倍）
- [ ] 混合检索（向量 + BM25，RRF 融合）
- [ ] cross-encoder 重排序
- [ ] 接入真实大模型后补一组端到端压测数据
