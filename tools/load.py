"""Fixed real-model workload, with durable terminal and interrupted measurements."""
import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4

import httpx

if __package__:
    from .runtime import ROOT, base_url, headers, load_env
else:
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
MEASURED_REQUESTS = 30


def percentile(values, probability):
    if not values:
        return None
    import math
    return sorted(values)[math.ceil(len(values) * probability) - 1]


async def main_async(args):
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:6]
    namespace = f"test-load-{run_id}"
    directory = ROOT / "artifacts/load" / f"{run_id}-{args.config}-c{args.concurrency}"
    directory.mkdir(parents=True)
    identity = headers("alice", namespace, args.config)
    config = configuration(args.config)
    rows, workers = [], []
    environment, interruption = {}, None
    measurement_started = measurement_finished = None
    phase = "namespace_setup"
    try:
        async with httpx.AsyncClient(base_url=base_url(), headers=identity, timeout=240, limits=httpx.Limits(max_connections=40)) as client:
            result = await client.post("/admin/namespaces/" + namespace, headers={"X-Admin-Token": os.environ["ADMIN_TOKEN"]})
            result.raise_for_status()

            async def one(index, warmup=False):
                row = {"index": index, "text": WORKLOAD[index % len(WORKLOAD)], "warmup": warmup, "success": False, "ttft_ms": None, "request_id": None, "state": "running", "phase": "session_setup", "duration_scope": "session_setup_failure"}
                started = time.perf_counter()
                setup_started = started
                for_text = []
                try:
                    result = await client.post("/sessions")
                    row["setup_http_status"] = result.status_code
                    result.raise_for_status()
                    session = result.json()["session_id"]
                    row["session_setup_ms"] = (time.perf_counter() - setup_started) * 1000
                    # Preserve the original successful measurement boundary: POST messages.
                    started = time.perf_counter()
                    row |= {"phase": "message", "duration_scope": "message"}
                    async with client.stream("POST", f"/sessions/{session}/messages", json={"text": row["text"], "idempotency_key": str(uuid4())}) as stream:
                        row["http_status"] = stream.status_code
                        stream.raise_for_status()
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
                                row["success"] = event["state"] == "completed" and bool("".join(for_text).strip()) and "error" not in row
                            elif event["event"] == "error":
                                row |= {"error": event["detail"], "state": event.get("state", "failed"), "success": False}
                    if row["state"] == "running":
                        row |= {"state": "failed", "error": "SSE ended without a terminal done event"}
                except asyncio.CancelledError:
                    row |= {"state": "cancelled", "error": "Load run interrupted while request was active", "success": False}
                    raise
                except Exception as exc:
                    row |= {"state": "failed", "error": type(exc).__name__ + ": " + str(exc), "success": False}
                except BaseException as exc:
                    row |= {"state": "cancelled", "error": type(exc).__name__ + ": load run aborted", "success": False}
                    raise
                finally:
                    row["answer"] = "".join(for_text)
                    row["duration_ms"] = (time.perf_counter() - started) * 1000
                    if row["phase"] == "session_setup":
                        row["session_setup_ms"] = row["duration_ms"]
                    rows.append(row)
                    print(f"{'warmup' if warmup else 'measured'} {index}: success={row['success']} duration_ms={row['duration_ms']:.0f}", flush=True)

            # Identical separately marked warm-up for each level; not included in percentiles.
            phase = "warmup"
            for index in range(len(WORKLOAD)):
                await one(index, warmup=True)
            queue = asyncio.Queue()
            for index in range(MEASURED_REQUESTS):
                queue.put_nowait(index)

            async def worker():
                while True:
                    try:
                        index = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    await one(index)

            phase = "measured"
            measurement_started = time.perf_counter()
            workers = [asyncio.create_task(worker()) for _ in range(args.concurrency)]
            try:
                await asyncio.gather(*workers)
            finally:
                # Stop siblings before the shared HTTP client closes. Otherwise a
                # closed client can turn the unstarted queue into spurious errors.
                for task in workers:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
            measurement_finished = time.perf_counter()
            phase = "health"
            try:
                response = await client.get("/health")
                response.raise_for_status()
                environment = response.json()
            except Exception as exc:
                environment = {"status": "unavailable", "error": type(exc).__name__ + ": " + str(exc)}
    except BaseException as exc:
        interruption = {"phase": phase, "type": type(exc).__name__, "detail": str(exc)}
        # Ensure all active one() finalizers have appended their rows before writing.
        for task in workers:
            if not task.done():
                task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        raise
    finally:
        elapsed = ((measurement_finished or time.perf_counter()) - measurement_started) if measurement_started is not None else 0.0
        measured = [row for row in rows if not row["warmup"]]
        success = [row for row in measured if row["success"]]
        ttft = [row["ttft_ms"] for row in success if row["ttft_ms"] is not None]
        duration = [row["duration_ms"] for row in measured]
        complete = interruption is None and len(measured) == MEASURED_REQUESTS
        report = {
            "configuration": config, "concurrency": args.concurrency,
            "expected_measured_requests": MEASURED_REQUESTS,
            "measured_requests": len(measured), "warmup_requests": len(rows) - len(measured),
            "run_complete": complete, "interruption": interruption,
            "successes": len(success), "success_rate": len(success) / len(measured) if measured else None,
            "errors": len(measured) - len(success), "elapsed_seconds": elapsed,
            "throughput_requests_s": len(measured) / elapsed if elapsed else None,
            "ttft_p50_ms_successes": percentile(ttft, .5), "ttft_p95_ms_successes": percentile(ttft, .95),
            "duration_p50_ms_all": percentile(duration, .5), "duration_p95_ms_all": percentile(duration, .95),
            "duration_scope": "Message HTTP latency; failures before a message are measured as session_setup_failure and individually labeled",
            "p95_limitation": "Nearest-rank estimate, n=30 only for complete runs; upper tail has substantial sampling uncertainty",
            "environment": environment, "local_model_monetary_cost": None,
        }
        (directory / "requests.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        (directory / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    load_env()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", choices=["baseline", "candidate"], required=True)
    parser.add_argument("--concurrency", choices=[1, 4, 8], type=int, required=True)
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
