"""Fixed real-model workload, 30 measured requests after separate warm-up."""
import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from runtime import ROOT, base_url, headers, load_env

sys.path.insert(0, str(ROOT))
from nimbus.config import configuration

WORKLOAD = [
    "Привет! Одним предложением опиши, чем ты можешь помочь.",
    "Какой максимальный размер файла на Team?",
    "Какой тариф у моей организации сейчас?",
    "Сколько дней хранится корзина на Business?",
    "Доступен ли SAML SSO на Starter?",
]


def percentile(values, probability):
    if not values:
        return None
    return sorted(values)[math.ceil(len(values) * probability) - 1]


async def main_async(args):
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:6]
    namespace = f"test-load-{run_id}"
    directory = ROOT / "artifacts/load" / f"{run_id}-{args.config}-c{args.concurrency}"
    directory.mkdir(parents=True)
    identity = headers("alice", namespace, args.config)
    rows = []
    async with httpx.AsyncClient(base_url=base_url(), headers=identity, timeout=240, limits=httpx.Limits(max_connections=40)) as client:
        result = await client.post("/admin/namespaces/" + namespace, headers={"X-Admin-Token": os.environ["ADMIN_TOKEN"]})
        result.raise_for_status()

        async def one(index, warmup=False):
            result = await client.post("/sessions")
            result.raise_for_status()
            session = result.json()["session_id"]
            row = {"index": index, "text": WORKLOAD[index % len(WORKLOAD)], "warmup": warmup, "success": False, "ttft_ms": None, "request_id": None}
            started = time.perf_counter()
            try:
                async with client.stream("POST", f"/sessions/{session}/messages", json={"text": row["text"], "idempotency_key": str(uuid4())}) as stream:
                    row["http_status"] = stream.status_code
                    stream.raise_for_status()
                    for_text = []
                    async for line in stream.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        event = json.loads(line[6:])
                        if event["event"] == "request":
                            row["request_id"] = event["request_id"]
                        elif event["event"] == "delta":
                            if row["ttft_ms"] is None and event["text"].strip():
                                row["ttft_ms"] = (time.perf_counter() - started) * 1000
                            for_text.append(event["text"])
                        elif event["event"] == "done":
                            row["state"] = event["state"]
                            row["metrics"] = event.get("metrics", {})
                            row["success"] = event["state"] == "completed" and bool(for_text)
                        elif event["event"] == "error":
                            row["error"] = event["detail"]
                    row["answer"] = "".join(for_text)
            except Exception as exc:
                row["error"] = type(exc).__name__ + ": " + str(exc)
            row["duration_ms"] = (time.perf_counter() - started) * 1000
            rows.append(row)
            print(f"{'warmup' if warmup else 'measured'} {index}: success={row['success']} duration_ms={row['duration_ms']:.0f}", flush=True)

        # Identical separately marked warm-up for each level; not included in percentiles.
        for index in range(len(WORKLOAD)):
            await one(index, warmup=True)
        queue = asyncio.Queue()
        for index in range(30):
            queue.put_nowait(index)
        async def worker():
            while not queue.empty():
                try:
                    index = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                await one(index)
        started = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(args.concurrency)))
        elapsed = time.perf_counter() - started
        environment = (await client.get("/health")).json()
    measured = [row for row in rows if not row["warmup"]]
    success = [row for row in measured if row["success"]]
    ttft = [row["ttft_ms"] for row in success if row["ttft_ms"] is not None]
    duration = [row["duration_ms"] for row in measured]
    report = {
        "configuration": configuration(args.config), "concurrency": args.concurrency,
        "measured_requests": len(measured), "warmup_requests": len(rows) - len(measured),
        "successes": len(success), "success_rate": len(success) / len(measured),
        "errors": len(measured) - len(success), "elapsed_seconds": elapsed,
        "throughput_requests_s": len(measured) / elapsed,
        "ttft_p50_ms_successes": percentile(ttft, .5), "ttft_p95_ms_successes": percentile(ttft, .95),
        "duration_p50_ms_all": percentile(duration, .5), "duration_p95_ms_all": percentile(duration, .95),
        "p95_limitation": "Nearest-rank estimate, n=30; upper tail has substantial sampling uncertainty",
        "environment": environment, "local_model_monetary_cost": None,
    }
    (directory / "requests.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    (directory / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    load_env()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", choices=["baseline", "candidate"], required=True)
    parser.add_argument("--concurrency", choices=[1, 4, 8], type=int, required=True)
    asyncio.run(main_async(parser.parse_args()))
