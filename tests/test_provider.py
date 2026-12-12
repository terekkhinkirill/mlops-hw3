import json
import time

import httpx
import pytest

from nimbus.config import configuration
from nimbus.provider import Ollama, ProviderError
from nimbus.tools import BudgetExceeded
from nimbus.tracing import Trace


def stream_body():
    return '\n'.join([json.dumps({"message": {"content": "ok"}, "done": False}), json.dumps({"message": {}, "done": True, "prompt_eval_count": 11, "eval_count": 2})]) + '\n'


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_model_retry_before_first_token(status):
    calls = []
    def transport(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(status, headers={"retry-after": "0.01"})
        return httpx.Response(200, text=stream_body())
    config = configuration()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        provider = Ollama(client, config)
        records = [item async for item in provider.stream([{"role": "user", "content": "hello"}], [], Trace("test", config), time.perf_counter() + 10, "test-provider")]
    assert len(calls) == 2
    assert records[0]["text"] == "ok"
    assert records[-1]["input_tokens"] == 11


async def test_timeout_retry_is_bounded():
    calls = []
    def transport(request):
        calls.append(request)
        raise httpx.ReadTimeout("test timeout")
    config = configuration()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(ProviderError):
            _ = [item async for item in Ollama(client, config).stream([], [], Trace("test", config), time.perf_counter() + 10, "test-provider")]
    assert len(calls) == config["max_retries"] + 1


async def test_partial_generation_is_never_retried():
    calls = []
    def transport(request):
        calls.append(request)
        return httpx.Response(200, text=json.dumps({"message": {"content": "prefix"}}) + '\n{broken\n')
    config = configuration()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(ProviderError):
            _ = [item async for item in Ollama(client, config).stream([], [], Trace("test", config), time.perf_counter() + 10, "test-provider")]
    assert len(calls) == 1


async def test_input_budget_checked_before_provider_request():
    def transport(request):
        raise AssertionError("Should not call the provider")
    config = configuration() | {"max_input_bytes_per_call": 1}
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(BudgetExceeded):
            _ = [item async for item in Ollama(client, config).stream([], [], Trace("test", config), time.perf_counter() + 10, "test-provider")]


async def test_remaining_output_budget_sent_before_inference():
    def transport(request):
        assert json.loads(request.content)["options"]["num_predict"] == 7
        return httpx.Response(200, text=stream_body())
    config = configuration()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        _ = [item async for item in Ollama(client, config).stream([], [], Trace("test", config), time.perf_counter() + 10, "test-provider", output_budget=7)]


async def test_truncated_output_is_not_a_completed_answer():
    final = json.dumps({"message": {"content": "partial"}, "done": True, "done_reason": "length", "eval_count": 5})
    config = configuration()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=final))) as client:
        with pytest.raises(BudgetExceeded):
            _ = [item async for item in Ollama(client, config).stream([], [], Trace("test", config), time.perf_counter() + 10, "test-provider")]
