# 压测报告

## 环境

| 项 | 配置 |
|---|---|
| CPU | 16 逻辑核（Windows 11） |
| Python | 3.12，FastAPI 0.165 / Uvicorn 0.55 / SQLAlchemy 2.1 |
| 数据库 | SQLite（已开 WAL + busy_timeout） |
| 向量库 | ChromaDB 1.5.9 Server 模式 |
| 缓存/限流 | fakeredis（进程内） |
| embedding | BAAI/bge-small-zh-v1.5，512 维，CPU 推理 |
| 大模型 | **stub 模式**（固定文本 + 15ms 分片延迟），不含真实上游耗时 |

压测工具：`bench/load_test.py`（自研，asyncio + httpx）。选它而不是 wrk/locust 的原因是能直接测到 **TTFT（首字延迟）**——流式场景下这比整体响应时间更能反映体验，而通用压测工具测不到。

配置：并发 20，每场景 400 请求，预热 20 个请求后开始统计。

## 结果

### 单进程（1 worker × 4 线程）

| 场景 | QPS | P50 | P95 | P99 | 错误率 | TTFT-P95 |
|---|---:|---:|---:|---:|---:|---:|
| health | 768.7 | 19ms | 60ms | 79ms | 0% | - |
| 文档列表 | 216.0 | 79ms | 145ms | 357ms | 0% | - |
| 流式问答 | 32.5 | 600ms | 689ms | 888ms | 0% | 641ms |
| 非流式问答 | 44.4 | 435ms | 524ms | 722ms | 0% | - |

### 4 进程（4 × 4 线程）

| 场景 | QPS | P50 | P95 | P99 | 错误率 | TTFT-P95 |
|---|---:|---:|---:|---:|---:|---:|
| health | 1255.6 | 13ms | 27ms | 42ms | 0% | - |
| 文档列表 | 667.8 | 28ms | 42ms | 50ms | 0% | - |
| 流式问答（关缓存） | 86.2 | 206ms | 365ms | 400ms | 0% | 338ms |
| 非流式问答（关缓存） | 110.7 | 145ms | 440ms | 1057ms | 0% | - |
| 流式问答（开缓存） | **108.9** | 177ms | 248ms | 270ms | 0% | 247ms |

水平扩展效果：流式问答 32.5 → 86.2 QPS（**2.65 倍**），P99 888ms → 400ms（**-55%**）。

## 优化记录

### 优化一：问题向量复用（QPS +46%，P99 -33%）

**问题**：语义缓存查询和向量检索各自调用一次 `embed_query`，同一个问题被向量化两遍。

**分析**：单次 embedding 仅 9.7ms，但并发 20 时被进程内全局锁串行化，20 个请求 × 2 次 = 40 次排队 ≈ 390ms，正好解释了基线 P50 的 590ms。

**修复**：`chat.py` 里向量化一次，语义缓存和检索共用同一个向量（`lookup(..., vector=)` / `retrieve(..., query_vector=)` / `store(..., vector=)`）。

**收益**（单进程，并发 20，200 请求）：

| 指标 | 优化前 | 优化后 | 变化 |
|---|---:|---:|---:|
| QPS | 29.3 | 42.8 | **+46%** |
| P50 | 590ms | 440ms | -25% |
| P99 | 1098ms | 732ms | **-33%** |

### 优化二：SQLite WAL 模式（消除 500 错误，P99 -93%）

**问题**：4 进程压测时出现 500 错误，P99 飙到 5702ms。

**根因**：`sqlite3.OperationalError: database is locked` —— 多进程并发写（每次问答都要写一条 `usage_logs`）。

**修复**：连接建立时执行 `PRAGMA journal_mode=WAL` + `busy_timeout=10000` + `synchronous=NORMAL`。WAL 让读写不互相阻塞。

**收益**（4 进程）：

| 指标 | 修复前 | 修复后 | 变化 |
|---|---:|---:|---:|
| 错误率 | 0.5%（500 错误） | 0% | 消除 |
| 流式 P99 | 5702ms | 400ms | **-93%** |
| 流式 QPS | 54.4 | 86.2 | +58% |

### 优化三：限制 PyTorch 线程数

**问题**：PyTorch 默认吃满所有核。4 个 worker 各自开 16 线程 = 64 线程抢 16 核，严重过度订阅，直接把吞吐打崩（表现为压测超时）。

**修复**：新增 `embed_threads` 配置，在加载模型前 `torch.set_num_threads()`。多进程时按 核数/进程数 设置（16 核 4 进程 → 每进程 4 线程）。

### 优化四：向量库外置

**问题**：4 进程同时访问嵌入式 Chroma（PersistentClient），报 `Could not connect to tenant default_tenant`。

**根因**：嵌入式 Chroma 底层是 SQLite，多进程并发读写同一数据目录会失败。

**修复**：新增 `chroma_host` / `chroma_port` 配置，配置后走 `HttpClient` 连接 Chroma Server。多进程部署必须用这个模式。

## 压测中发现并修复的隐藏 bug

**限流器从未生效。** 压测发 200 个请求（限额 30/分钟）却 0% 错误，逐个排查后发现：

1. 原实现用 Lua 脚本 + `EVALSHA`，而 **fakeredis 不支持 `evalsha`**；
2. 中间件捕获异常后"降级放行"，且**没有任何日志** —— 看起来在工作，实际从没生效。

修复：改用 `MULTI/EXEC` 事务实现（真 Redis 与 fakeredis 都支持，原子性同样有保证），降级时记录 ERROR 日志并只告警一次。

顺带修掉一个逻辑缺陷：被拒绝的请求原本也会写入滑动窗口，导致持续被限流的客户端窗口永远满载，等于**永久封禁**。改为先计数、放行才写入。

已补 7 个测试覆盖（`tests/test_rate_limit.py`），含真实 HTTP 路径上的 429 断言。

## 瓶颈分析

当前单进程 32.5 QPS 的瓶颈是 **embedding 推理被进程内全局锁串行化**。

`Embedder` 用 `asyncio.Lock` 限制并发为 1，理由是「同一模型多线程推理会互相抢 CPU」。但这让 embedding 成为全链路的串行点：

```
单次 embedding 9.7ms → 理论上限 ≈ 103 次/秒
每次问答 1 次 embedding（优化后）→ 理论上限 ≈ 103 QPS
实测单进程 32.5 QPS，4 进程 86.2 QPS
```

多进程能绕开这个锁（每个进程一把），所以扩展效果接近线性。**更彻底的解法是请求级批处理**：把并发到达的 embedding 请求攒成一批送进模型（batch_size=16 时单批约 30ms 处理 16 条，均摊每条不到 2ms），预计单进程吞吐能再提升数倍。这是下一步最值得做的优化。

其他观察：

- **TTFT ≈ 总延迟**：说明时间几乎全花在检索上，流式传输本身开销可忽略。真实场景下 TTFT 还会叠加首 token 生成时间。
- **语义缓存收益明显**：4 进程下开缓存 108.9 QPS vs 关缓存 86.2 QPS（+26%），P99 270ms vs 400ms。注意压测重复问同一问题，命中率接近 100%，真实场景的收益取决于问题分布。
- **文档列表 216 QPS 偏低**：主因是 fakeredis（纯 Python 实现）的限流事务开销。换真实 Redis 后应显著提升。

## 复现方式

```bash
# 1. 启动 Chroma Server（多进程模式必需）
chroma run --path ./data/chroma --port 8200

# 2. 启动 4 个节点
for p in 8101 8102 8103 8104; do
  DOCMIND_LLM_STUB=true DOCMIND_EMBED_THREADS=4 \
  DOCMIND_CHROMA_HOST=127.0.0.1 DOCMIND_CHROMA_PORT=8200 \
  DOCMIND_RATE_LIMIT_PER_MINUTE=1000000 \
  uvicorn app.main:app --port $p &
done

# 3. 压测
python bench/load_test.py \
  --targets http://127.0.0.1:8101,http://127.0.0.1:8102,http://127.0.0.1:8103,http://127.0.0.1:8104 \
  --concurrency 20 --requests 400 --warmup 20
```

注意：压测账号的 `daily_token_quota` 需要调高，否则跑几百个请求就会触发配额拦截（实测 400 个流式请求约消耗 20 万 token）。

## 局限说明

1. **大模型是 stub**。当前数字只反映框架自身开销（检索 + 向量化 + 序列化 + SSE 传输），不含真实上游耗时。真实场景下 TTFT 会叠加网络往返和首 token 生成时间，通常在数百毫秒到数秒量级。
2. **fakeredis 进程内隔离**。多进程下每个进程有独立的限流计数和配额，实际配额会被放大 N 倍。生产必须换真实 Redis。
3. **SQLite 写并发有限**。WAL 缓解了锁冲突，但每次问答都写 `usage_logs`，写入量大的场景应换 PostgreSQL。
4. **单机测试**。多进程是同一台机器上的 4 个进程，未验证跨机器部署的网络开销。
