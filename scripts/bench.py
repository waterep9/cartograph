"""目录服务压测：对运行中的服务打 HTTP 负载，输出吞吐与分位延迟。

用法：

    python scripts/bench.py --base-url http://127.0.0.1:8080 --token-file data/admin.token \
        --concurrency 1,4,8 --seconds 3

说明：被测的是**元数据目录控制面**（总览聚合、搜索、资产详情、血缘影响面、治理发现），
不是数据面。吞吐上限受 Python 单进程 GIL 限制：并发上升时吞吐持平、延迟线性上升
属于预期，报告如实呈现，不修饰成"线性扩展"。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import threading
import time

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))
    return ordered[index]


def load_workload(client: httpx.Client, base: str, headers: dict) -> list[tuple[str, str]]:
    assets = client.get(base + "/api/assets?limit=50", headers=headers).json()["items"]
    if not assets:
        raise SystemExit("数据库没有资产，请先执行 python -m cartograph.cli seed 或写入数据")
    target = assets[0]["id"]
    change_asset = None
    for a in assets:
        if a["column_count"] >= 2:
            change_asset = a
            break
    workload = [
        ("overview", "/api/overview"),
        ("search", "/api/search?q=order"),
        ("findings", "/api/governance/findings"),
        ("asset_detail", f"/api/assets/{target}"),
        ("lineage_impact", f"/api/assets/{target}/impact"),
    ]
    if change_asset:
        workload.append(("asset_columns", f"/api/assets/{change_asset['id']}"))
    return [(name, base + path) for name, path in workload]


def run_concurrency(headers: dict, targets: list[tuple[str, str]], concurrency: int, seconds: float) -> dict:
    per_thread: list[dict[str, list[float]]] = [
        {name: [] for name, _ in targets} for _ in range(concurrency)
    ]
    errors = [0] * concurrency
    barrier = threading.Barrier(concurrency + 1)
    end_at = [0.0] * concurrency
    start_at = [0.0] * concurrency

    def worker(index: int) -> None:
        client = httpx.Client(timeout=15.0, limits=httpx.Limits(max_connections=4, max_keepalive_connections=4))
        try:
            # 预热连接，不计入窗口
            client.get(targets[0][1], headers=headers)
            barrier.wait()
            start_at[index] = time.perf_counter()
            deadline = start_at[index] + seconds
            counts = {name: 0 for name, _ in targets}
            while time.perf_counter() < deadline:
                for name, url in targets:
                    t0 = time.perf_counter()
                    try:
                        res = client.get(url, headers=headers)
                        if res.status_code != 200:
                            errors[index] += 1
                    except Exception:
                        errors[index] += 1
                    dt = (time.perf_counter() - t0) * 1000.0
                    per_thread[index][name].append(dt)
                    counts[name] += 1
            end_at[index] = time.perf_counter()
        finally:
            client.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(concurrency)]
    for t in threads:
        t.start()
    barrier.wait()
    for t in threads:
        t.join()
    window = max(end_at) - min(start_at)
    total = sum(len(v) for d in per_thread for v in d.values())
    all_lat = [x for d in per_thread for v in d.values() for x in v]
    per_endpoint = {}
    for name, _ in targets:
        vals = [x for d in per_thread for x in d[name]]
        per_endpoint[name] = {
            "count": len(vals),
            "rps": round(len(vals) / window, 1),
            "p50_ms": round(percentile(vals, 0.50), 2),
            "p95_ms": round(percentile(vals, 0.95), 2),
            "p99_ms": round(percentile(vals, 0.99), 2),
        }
    return {
        "concurrency": concurrency,
        "seconds": round(window, 2),
        "requests": total,
        "rps": round(total / window, 1),
        "p50_ms": round(percentile(all_lat, 0.50), 2),
        "p95_ms": round(percentile(all_lat, 0.95), 2),
        "p99_ms": round(percentile(all_lat, 0.99), 2),
        "mean_ms": round(statistics.fmean(all_lat), 2),
        "errors": sum(errors),
        "endpoints": per_endpoint,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--token", default=None)
    parser.add_argument("--token-file", default=None)
    parser.add_argument("--concurrency", default="1,4,8")
    parser.add_argument("--seconds", type=float, default=3.0)
    parser.add_argument("--out", default=os.path.join(ROOT, "data", "bench.json"))
    args = parser.parse_args(argv)
    base = args.base_url.rstrip("/")
    token = args.token
    if not token:
        path = args.token_file or os.path.join(ROOT, "data", "admin.token")
        token = open(path, encoding="utf-8").read().strip()
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(timeout=15.0) as client:
        targets = load_workload(client, base, headers)
    results = []
    for concurrency in [int(x) for x in args.concurrency.split(",") if x.strip()]:
        res = run_concurrency(headers, targets, concurrency, args.seconds)
        results.append(res)
        print(
            f"c={concurrency:<2} rps={res['rps']:>7} p50={res['p50_ms']:>6}ms p95={res['p95_ms']:>7}ms "
            f"p99={res['p99_ms']:>7}ms err={res['errors']} ({res['requests']} req / {res['seconds']}s)"
        )
        for name, stats in res["endpoints"].items():
            print(
                f"    {name:<15} n={stats['count']:<5} rps={stats['rps']:<7} p50={stats['p50_ms']:<6} "
                f"p95={stats['p95_ms']:<7} p99={stats['p99_ms']}"
            )
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(results, handle, ensure_ascii=False, indent=2)
    print(f"saved -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
