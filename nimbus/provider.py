import asyncio
import json
import os
import time

import httpx

from nimbus.config import canonical
from nimbus.db import take_fault
from nimbus.tools import BudgetExceeded


class ProviderError(Exception):
    pass


class Ollama:
    def __init__(self, client, config, pool=None):
        self.client, self.config, self.pool = client, config, pool
        self.semaphore = asyncio.Semaphore(config["max_parallel_llm"])

    async def stream(self, messages, tools, trace, deadline, namespace, output_budget=None):
        payload = {
            "model": self.config["model"], "messages": messages,
            "stream": True, "think": self.config["think"], "keep_alive": "1h",
            "options": {"temperature": self.config["temperature"], "seed": self.config["seed"], "num_ctx": self.config["num_ctx"], "num_predict": min(self.config["max_output_tokens"], output_budget if output_budget is not None else self.config["max_output_tokens"])},
        }
        if tools:
            payload["tools"] = tools
        if len(canonical(payload).encode()) > self.config["max_input_bytes_per_call"]:
            raise BudgetExceeded("Input byte budget exhausted before inference")
        url = os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/") + "/api/chat"
        acquired = False
        try:
            with trace.step("llm.queue", {"parallel_limit": self.config["max_parallel_llm"]}):
                await self.semaphore.acquire()
                acquired = True
            for attempt in range(self.config["max_retries"] + 1):
                emitted = False
                wait = 0.2 * 2 ** attempt
                started = time.perf_counter()
                first_text = None
                try:
                    if self.pool:
                        for fault, status in [("model_429_once", 429), ("model_5xx_once", 503), ("model_timeout_once", 0)]:
                            if await take_fault(self.pool, namespace, fault):
                                if status == 0:
                                    raise httpx.ReadTimeout("Injected model timeout")
                                raise httpx.HTTPStatusError("Injected model failure", request=httpx.Request("POST", url), response=httpx.Response(status, headers={"retry-after": "0.1"}))
                    with trace.step("llm", {"model": self.config["model"], "prompt_version": self.config["prompt_version"], "attempt": attempt, "messages": messages, "parameters": payload["options"], "tool_names": [t["function"]["name"] for t in tools]}) as event:
                        async with self.client.stream("POST", url, json=payload, timeout=min(self.config["provider_timeout_seconds"], max(0.1, deadline - time.perf_counter()))) as response:
                            response.raise_for_status()
                            finished = False
                            async for line in response.aiter_lines():
                                if not line:
                                    continue
                                chunk = json.loads(line)
                                if chunk.get("error"):
                                    raise ProviderError(str(chunk["error"])[:200])
                                message = chunk.get("message", {})
                                if message.get("tool_calls"):
                                    emitted = True
                                    yield {"kind": "tools", "calls": message["tool_calls"]}
                                if message.get("content"):
                                    emitted = True
                                    if first_text is None and message["content"].strip():
                                        first_text = (time.perf_counter() - started) * 1000
                                    yield {"kind": "text", "text": message["content"]}
                                if chunk.get("done"):
                                    finished = True
                                    usage = {"input_tokens": chunk.get("prompt_eval_count"), "output_tokens": chunk.get("eval_count"), "provider_ttft_ms": first_text, "wall_ms": (time.perf_counter() - started) * 1000, "done_reason": chunk.get("done_reason"), "cost": None, "cost_unavailable_reason": "Local model: no hardware/energy monetary assumptions", "attempt": attempt}
                                    for field in ["total_duration", "load_duration", "prompt_eval_duration", "eval_duration"]:
                                        usage[field + "_ms"] = chunk.get(field, 0) / 1e6
                                    event["output"] = usage
                                    yield {"kind": "usage", **usage}
                                    if chunk.get("done_reason") == "length":
                                        raise BudgetExceeded("Model output token limit reached; partial answer not committed")
                            if not finished:
                                raise ProviderError("Provider stream ended without a final record")
                    return
                except (httpx.HTTPError, ValueError) as exc:
                    code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                    retryable = code is None or code == 429 or code >= 500
                    if emitted or not retryable or attempt >= self.config["max_retries"]:
                        raise ProviderError("Model transport/status error; partial streams are not retried") from exc
                    if isinstance(exc, httpx.HTTPStatusError):
                        try:
                            wait = max(0.0, float(exc.response.headers.get("retry-after", wait)))
                        except ValueError:
                            pass
                    if time.perf_counter() + wait >= deadline:
                        raise BudgetExceeded("Model retry exceeds request deadline")
                    with trace.step("llm.retry", {"attempt": attempt + 1, "http_status": code, "wait_seconds": wait}):
                        await asyncio.sleep(wait)
        finally:
            if acquired:
                self.semaphore.release()
