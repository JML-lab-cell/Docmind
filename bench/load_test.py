"""异步压测器：统计 QPS、延迟分位数、TTFT 与错误率。

用法：
    python bench/load_test.py --scenario query --concurrency 20 --requests 200
    python bench/load_test.py --scenario all --concurrency 50 --requests 500

设计说明：
- 用 asyncio + httpx 而不是 wrk/ab：可以直接测到 TTFT（首字延迟），
  这是流式场景下最能反映体验的指标，而通用压测工具只能测整体响应时间。
- 预热阶段丢弃结果，避免首次加载 embedding 模型的耗时污染统计。
- 延迟分位数用线性插值，避免样本量小时分位数失真。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from dataclasses import dataclass, field

import httpx

BASE_URL = "http://127.0.0.1:8000"
API = f"{BASE_URL}/api/v1"

# 压测时可能指向多个后端节点（多进程部署），按请求轮询分发。
# Windows 下 uvicorn --workers N 存在 socket 共享问题（WinError 10022），
# 因此用"多个独立进程监听不同端口 + 客户端轮询"来模拟水平扩展。
_TARGETS: list[str] = [BASE_URL]
_counter = 0


def set_targets(urls: list[str]) -> None:
    global _TARGETS
    _TARGETS = urls or [BASE_URL]


def next_target() -> str:
    """轮询取下一个节点地址。"""
    global _counter
    target = _TARGETS[_counter % len(_TARGETS)]
    _counter += 1
    return target


def api_of(base: str) -> str:
    return f"{base}/api/v1"


@dataclass
class Result:
    latencies_ms: list[float] = field(default_factory=list)
    ttft_ms: list[float] = field(default_factory=list)
    errors: int = 0
    error_samples: list[str] = field(default_factory=list)
    status_counts: dict[int, int] = field(default_factory=dict)

    def record_status(self, code: int) -> None:
        self.status_counts[code] = self.status_counts.get(code, 0) + 1

    @property
    def total(self) -> int:
        return len(self.latencies_ms) + self.errors


def percentile(values: list[float], p: float) -> float:
    """线性插值分位数。样本量小的时候比直接取下标更平滑。"""
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    idx = (len(s) - 1) * p / 100
    lo, hi = int(idx), min(int(idx) + 1, len(s) - 1)
    frac = idx - lo
    return s[lo] + (s[hi] - s[lo]) * frac


def summarize(name: str, res: Result, wall_seconds: float) -> dict:
    ok = len(res.latencies_ms)
    total = res.total
    report = {
        "scenario": name,
        "requests": total,
        "success": ok,
        "errors": res.errors,
        "error_rate": round(res.errors / total * 100, 2) if total else 0.0,
        "qps": round(ok / wall_seconds, 1) if wall_seconds else 0.0,
        "latency_p50": round(percentile(res.latencies_ms, 50), 1),
        "latency_p95": round(percentile(res.latencies_ms, 95), 1),
        "latency_p99": round(percentile(res.latencies_ms, 99), 1),
        "latency_max": round(max(res.latencies_ms), 1) if res.latencies_ms else 0.0,
        "latency_mean": round(statistics.fmean(res.latencies_ms), 1) if res.latencies_ms else 0.0,
        "status": dict(sorted(res.status_counts.items())),
    }
    if res.ttft_ms:
        report.update(
            {
                "ttft_p50": round(percentile(res.ttft_ms, 50), 1),
                "ttft_p95": round(percentile(res.ttft_ms, 95), 1),
                "ttft_p99": round(percentile(res.ttft_ms, 99), 1),
            }
        )
    if res.error_samples:
        report["error_samples"] = res.error_samples[:3]
    return report


async def get_token(client: httpx.AsyncClient, email: str, password: str) -> str:
    """登录取 token；账号不存在则先注册。"""
    await client.post(f"{API}/auth/register", json={"email": email, "password": password})
    r = await client.post(f"{API}/auth/login", json={"email": email, "password": password})
    r.raise_for_status()
    return r.json()["access_token"]


# ---------- 各场景 ----------


async def scenario_health(client: httpx.AsyncClient, res: Result) -> None:
    """健康检查：纯框架开销基线。"""
    t0 = time.perf_counter()
    r = await client.get(f"{next_target()}/health")
    res.record_status(r.status_code)
    if r.status_code == 200:
        res.latencies_ms.append((time.perf_counter() - t0) * 1000)
    else:
        res.errors += 1


async def scenario_list_docs(client: httpx.AsyncClient, res: Result) -> None:
    """文档列表：JWT 校验 + SQL 查询，典型的轻量读接口。"""
    t0 = time.perf_counter()
    r = await client.get(f"{api_of(next_target())}/documents")
    res.record_status(r.status_code)
    if r.status_code == 200:
        res.latencies_ms.append((time.perf_counter() - t0) * 1000)
    else:
        res.errors += 1
        res.error_samples.append(f"{r.status_code} {r.text[:80]}")


async def scenario_query_stream(client: httpx.AsyncClient, res: Result) -> None:
    """流式问答：检索 + 向量化 + SSE 全链路，记录 TTFT。"""
    payload = {"question": "什么是检索增强生成？它的核心流程是什么？", "stream": True}
    t0 = time.perf_counter()
    ttft: float | None = None
    ok = False
    try:
        async with client.stream("POST", f"{api_of(next_target())}/chat/query", json=payload) as r:
            res.record_status(r.status_code)
            if r.status_code != 200:
                res.errors += 1
                res.error_samples.append(f"{r.status_code} {await r.aread()!r:.80}")
                return
            async for line in r.aiter_lines():
                if ttft is None and line.startswith("data:"):
                    ttft = (time.perf_counter() - t0) * 1000
                # 读到 done 事件即视为成功
                if line.startswith("event: done"):
                    ok = True
                    break
    except Exception as exc:
        res.errors += 1
        res.error_samples.append(repr(exc)[:80])
        return

    if ok:
        res.latencies_ms.append((time.perf_counter() - t0) * 1000)
        if ttft is not None:
            res.ttft_ms.append(ttft)
    else:
        res.errors += 1
        res.error_samples.append("流未正常结束（缺少 done 事件）")


async def scenario_query_json(client: httpx.AsyncClient, res: Result) -> None:
    """非流式问答：对比流式，看同等工作量下的延迟差异。"""
    payload = {"question": "语义缓存的相似度阈值是多少？", "stream": False}
    t0 = time.perf_counter()
    r = await client.post(f"{api_of(next_target())}/chat/query", json=payload)
    res.record_status(r.status_code)
    if r.status_code == 200:
        res.latencies_ms.append((time.perf_counter() - t0) * 1000)
    else:
        res.errors += 1
        res.error_samples.append(f"{r.status_code} {r.text[:80]}")


SCENARIOS = {
    "health": scenario_health,
    "list_docs": scenario_list_docs,
    "query_stream": scenario_query_stream,
    "query_json": scenario_query_json,
}


async def run_scenario(
    name: str,
    func,
    concurrency: int,
    requests: int,
    warmup: int,
    headers: dict,
) -> dict:
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)
    timeout = httpx.Timeout(60.0, connect=10.0)

    async with httpx.AsyncClient(
        base_url=BASE_URL, headers=headers, limits=limits, timeout=timeout
    ) as client:
        # 预热：结果丢弃，让连接池、模型缓存、JIT 都先热起来
        warm = Result()
        await asyncio.gather(*[func(client, warm) for _ in range(warmup)])

        res = Result()
        t0 = time.perf_counter()
        sem = asyncio.Semaphore(concurrency)

        async def guarded() -> None:
            async with sem:
                await func(client, res)

        await asyncio.gather(*[guarded() for _ in range(requests)])
        wall = time.perf_counter() - t0

    return summarize(name, res, wall)


async def main() -> None:
    parser = argparse.ArgumentParser(description="DocMind 压测")
    parser.add_argument(
        "--scenario",
        default="all",
        choices=[*SCENARIOS.keys(), "all"],
        help="压测场景",
    )
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--warmup", type=int, default=10)
    parser.add_argument("--email", default="bench@example.com")
    parser.add_argument("--password", default="bench1234")
    parser.add_argument(
        "--targets",
        default="",
        help="多个后端地址，逗号分隔，例如 http://127.0.0.1:8001,http://127.0.0.1:8002",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 便于后续汇总")
    args = parser.parse_args()

    if args.targets:
        set_targets([t.strip() for t in args.targets.split(",") if t.strip()])

    # 用第一个节点注册登录（账号在同一个数据库里，所有节点共享）
    async with httpx.AsyncClient(base_url=_TARGETS[0], timeout=30.0) as client:
        token = await get_token(client, args.email, args.password)
    headers = {"Authorization": f"Bearer {token}"}

    names = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    reports = []
    for name in names:
        print(f"→ 压测 {name} (并发={args.concurrency}, 请求={args.requests}) ...", flush=True)
        report = await run_scenario(
            name,
            SCENARIOS[name],
            args.concurrency,
            args.requests,
            args.warmup,
            headers,
        )
        reports.append(report)

    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return

    print()
    header = f"{'场景':<14}{'QPS':>8}{'P50':>9}{'P95':>9}{'P99':>9}{'错误率':>9}{'TTFT-P95':>11}"
    print(header)
    print("-" * len(header))
    for r in reports:
        ttft = f"{r['ttft_p95']:.0f}ms" if "ttft_p95" in r else "-"
        print(
            f"{r['scenario']:<14}{r['qps']:>8.1f}{r['latency_p50']:>8.0f}ms"
            f"{r['latency_p95']:>8.0f}ms{r['latency_p99']:>8.0f}ms"
            f"{r['error_rate']:>8.1f}%{ttft:>11}"
        )
    for r in reports:
        if r.get("error_samples"):
            print(f"\n[{r['scenario']}] 错误样例: {r['error_samples']}")


if __name__ == "__main__":
    asyncio.run(main())
