"""Regression checks found during independent review; all inference is scripted."""
import asyncio
import copy
import json
import os
import threading
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from starlette.requests import Request

from nimbus import api
from nimbus.agent import is_pure_greeting
from nimbus.config import configuration
from nimbus.contracts import Message
from nimbus.retrieval import memories, rebuild_memories, save_memory, search, seed_documents


class Capture:
    def __init__(self, replies, gate=None):
        self.replies = list(replies)
        self.inputs = []
        self.started = asyncio.Event()
        self.two_started = asyncio.Event()
        self.gate = gate

    async def stream(self, messages, *args, **kwargs):
        self.inputs.append(copy.deepcopy(messages))
        self.started.set()
        if len(self.inputs) >= 2:
            self.two_started.set()
        yield {"kind": "text", "text": self.replies.pop(0)}
        if self.gate:
            await self.gate.wait()
        yield {"kind": "usage", "input_tokens": 30, "output_tokens": 5}


def install(apps, provider):
    apps.api.state.providers["baseline"] = provider


async def new_session(apps):
    response = await apps.client.post("/sessions")
    response.raise_for_status()
    return response.json()["session_id"]


async def send(apps, session, text):
    return await apps.client.post(f"/sessions/{session}/messages", json={"text": text, "idempotency_key": uuid4().hex})


async def remember(apps, value):
    response = await apps.client.put("/memories/review_fact", json={"memory_key": "review_fact", "value": value})
    response.raise_for_status()


def input_text(provider, index=-1):
    return json.dumps(provider.inputs[index], ensure_ascii=False)


async def test_same_session_delete_cannot_resurrect_fact_from_completed_history(apps):
    marker = "FORGOTTEN-FACT-593-REVIEW"
    await remember(apps, marker)
    session = await new_session(apps)
    provider = Capture([marker, "Сохранённой заметки нет", "Продолжим"])
    install(apps, provider)
    await send(apps, session, "Какая моя личная заметка?")
    assert marker in input_text(provider)
    (await apps.client.delete("/memories/review_fact")).raise_for_status()
    await send(apps, session, "Какая моя личная заметка теперь?")
    assert marker not in input_text(provider)
    await send(apps, session, "Продолжим разговор")
    assert "Сохранённой заметки нет" in input_text(provider)
    assert marker not in input_text(provider)
    # Historical audit is preserved, but never reused as model context after deletion.
    history = (await apps.client.get(f"/sessions/{session}")).json()["messages"]
    assert any(marker in row["content"] for row in history)


async def test_same_session_update_removes_superseded_fact_from_context(apps):
    old, new = "OLD-PREFERENCE-863-REVIEW", "NEW-PREFERENCE-294-REVIEW"
    await remember(apps, old)
    session = await new_session(apps)
    provider = Capture([old, new])
    install(apps, provider)
    await send(apps, session, "Какое моё предпочтение?")
    await remember(apps, new)
    await send(apps, session, "Какое моё актуальное предпочтение?")
    assert new in input_text(provider)
    assert old not in input_text(provider)


async def test_delete_waits_for_active_generation_then_filters_its_history(apps):
    marker = "ACTIVE-FACT-936-REVIEW"
    await remember(apps, marker)
    session = await new_session(apps)
    gate = asyncio.Event()
    provider = Capture([marker], gate)
    install(apps, provider)
    generation = asyncio.create_task(send(apps, session, "Какая моя сохранённая заметка?"))
    deletion = None
    try:
        await asyncio.wait_for(provider.started.wait(), 2)
        deletion = asyncio.create_task(apps.client.delete("/memories/review_fact"))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(deletion), .1)
        # A waiting writer must not turn the same-session conflict into a queued
        # request that is silently accepted only after the first generation ends.
        conflict = await asyncio.wait_for(send(apps, session, "Ещё запрос"), 1)
        assert conflict.status_code == 409
        gate.set()
        (await asyncio.wait_for(generation, 2)).raise_for_status()
        (await asyncio.wait_for(deletion, 2)).raise_for_status()
        fresh = Capture(["Заметка отсутствует"])
        install(apps, fresh)
        await send(apps, session, "Что осталось в моей памяти?")
        assert marker not in input_text(fresh)
    finally:
        gate.set()
        await asyncio.gather(generation, *( [deletion] if deletion else []), return_exceptions=True)


async def test_owner_read_lock_allows_parallel_sessions_and_other_owner_write(apps):
    first, second = await new_session(apps), await new_session(apps)
    gate = asyncio.Event()
    provider = Capture(["Один", "Два"], gate)
    install(apps, provider)
    requests = [asyncio.create_task(send(apps, session, "Привет")) for session in [first, second]]
    try:
        await asyncio.wait_for(provider.two_started.wait(), 2)
        response = await asyncio.wait_for(apps.client.put("/memories/review_fact", headers={"Authorization": "Bearer " + os.environ["BORIS_TOKEN"]}, json={"memory_key": "review_fact", "value": "Другой пользователь"}), 2)
        response.raise_for_status()
    finally:
        gate.set()
        responses = await asyncio.gather(*requests, return_exceptions=True)
    assert all(not isinstance(response, BaseException) and response.status_code == 200 for response in responses)


async def test_exact_greeting_skips_memory_embedding_retrieval_and_http_tools(apps, monkeypatch):
    assert is_pure_greeting("Привет!") and is_pure_greeting("HELLO")
    assert not is_pure_greeting("Привет! Какой у нас тариф?")
    async def forbidden(*args, **kwargs):
        raise AssertionError("Pure greeting must not access retrieval or HTTP tools")
    monkeypatch.setattr("nimbus.agent.memories", forbidden)
    monkeypatch.setattr("nimbus.agent.Tools.execute", forbidden)
    provider = Capture(["Здравствуйте!"])
    install(apps, provider)
    response = await send(apps, await new_session(apps), "Привет!")
    assert response.status_code == 200
    assert provider.inputs


async def test_older_current_document_arriving_after_newer_never_rolls_back(store, actor):
    document = {"document_id": "review_late_version", "version": 2, "title": "Review", "text": "Новый лимит 47.", "scope": "public", "tenant_id": None, "status": "current", "source_kind": "manual"}
    await seed_documents(store.pool, store.embeddings, configuration(), store.namespace, [document])
    await seed_documents(store.pool, store.embeddings, configuration(), store.namespace, [document | {"version": 1, "text": "Старый лимит 23."}])
    found = await search(store.pool, store.embeddings, actor, "лимит", configuration() | {"top_k": 100})
    rows = [row for row in found["documents"] if row["document_id"] == document["document_id"]]
    assert rows and {row["version"] for row in rows} == {2}


async def test_acquire_failure_releases_admission(apps):
    session = await new_session(apps)
    original = apps.api.state.pool
    class BrokenPool:
        def __getattr__(self, name):
            return getattr(original, name)
        async def acquire(self, **kwargs):
            raise RuntimeError("Injected acquire failure")
    apps.api.state.pool = BrokenPool()
    capacity = apps.api.state.parallel._value
    try:
        with pytest.raises(RuntimeError, match="Injected acquire failure"):
            await send(apps, session, "Привет")
    finally:
        apps.api.state.pool = original
    assert apps.api.state.parallel._value == capacity


async def test_commit_failure_releases_session_and_admission_without_assistant_history(apps):
    session = await new_session(apps)
    original = apps.api.state.pool
    class FailedCommit:
        async def __aenter__(self):
            raise RuntimeError("Injected commit acquisition failure")
        async def __aexit__(self, *args):
            pass
    class BrokenPool:
        def __init__(self):
            self.calls = 0
        def __getattr__(self, name):
            return getattr(original, name)
        def acquire(self, **kwargs):
            self.calls += 1
            return FailedCommit() if self.calls == 2 else original.acquire(**kwargs)
    apps.api.state.pool = BrokenPool()
    capacity = apps.api.state.parallel._value
    install(apps, Capture(["Сгенерировано"]))
    try:
        with pytest.raises(Exception):
            await send(apps, session, "Привет")
    finally:
        apps.api.state.pool = original
    assert apps.api.state.parallel._value == capacity
    history = (await apps.client.get(f"/sessions/{session}")).json()["messages"]
    assert not any(row["role"] == "assistant" for row in history)
    assert all(row["state"] != "running" for row in history)
    install(apps, Capture(["Новый запрос выполнен"]))
    assert (await send(apps, session, "Привет")).status_code == 200


async def test_cleanup_failure_still_returns_admission():
    class Connection:
        terminated = False
        async def execute(self, *args):
            raise RuntimeError("Injected cleanup failure")
        def terminate(self):
            self.terminated = True
    class Pool:
        async def release(self, *args):
            raise RuntimeError("Injected reset failure")
    state = SimpleNamespace(pool=Pool(), parallel=asyncio.Semaphore(1))
    resources = api.RequestResources(SimpleNamespace(app=SimpleNamespace(state=state)))
    await resources.admit()
    connection = resources.conn = Connection()
    resources.session_key = "s"
    await resources.release()
    assert connection.terminated
    assert state.parallel._value == 1


async def test_confirm_and_memory_writers_share_message_admission(apps, store):
    await remember(apps, "До запроса")
    apps.api.state.parallel = asyncio.Semaphore(1)
    gate = asyncio.Event()
    provider = Capture(["Здравствуйте"], gate)
    install(apps, provider)
    generation = asyncio.create_task(send(apps, await new_session(apps), "Привет"))
    try:
        await asyncio.wait_for(provider.started.wait(), 2)
        responses = [
            await apps.client.put("/memories/review_fact", json={"memory_key": "review_fact", "value": "Новое"}),
            await apps.client.delete("/memories/review_fact"),
            await apps.client.post(f"/proposals/{uuid4()}/confirm", json={"idempotency_key": "review", "payload_hash": "0" * 64}),
            await apps.client.post(f"/admin/namespaces/{store.namespace}/rebuild-memory"),
            await apps.client.get("/memories"),
            await apps.client.post("/knowledge/search", json={"query": "лимит"}),
        ]
        assert all(response.status_code == 429 for response in responses)
    finally:
        gate.set()
        await generation
    assert apps.api.state.parallel._value == 1


async def test_cancellation_during_acquire_does_not_consume_capacity(apps):
    session = await new_session(apps)
    original = apps.api.state.pool
    entered = asyncio.Event()
    class WaitingPool:
        def __getattr__(self, name):
            return getattr(original, name)
        async def acquire(self, **kwargs):
            entered.set()
            await asyncio.Event().wait()
    apps.api.state.pool = WaitingPool()
    capacity = apps.api.state.parallel._value
    pending = asyncio.create_task(send(apps, session, "Привет"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        apps.api.state.pool = original
    assert apps.api.state.parallel._value == capacity


async def test_rebuild_serializes_new_owner_write_without_losing_current_vector(store, actor):
    await save_memory(store.pool, store.embeddings, actor, "one", "Первый факт")
    started, gate = asyncio.Event(), asyncio.Event()
    class PausedEmbedding:
        async def encode(self, texts):
            started.set()
            await gate.wait()
            return await store.embeddings.encode(texts)
    rebuild = asyncio.create_task(rebuild_memories(store.pool, PausedEmbedding(), store.namespace))
    write = None
    boris = replace(actor, user_id="boris", tenant_id="borealis")
    try:
        await asyncio.wait_for(started.wait(), 2)
        write = asyncio.create_task(save_memory(store.pool, store.embeddings, boris, "new", "CURRENT-NEW-OWNER-328"))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(write), .1)
        gate.set()
        await asyncio.wait_for(rebuild, 2)
        await asyncio.wait_for(write, 2)
        found = await memories(store.pool, store.embeddings, boris, "заметка")
        assert [row["value"] for row in found] == ["CURRENT-NEW-OWNER-328"]
    finally:
        gate.set()
        await asyncio.gather(rebuild, *( [write] if write else []), return_exceptions=True)


async def test_server_ttft_ignores_whitespace_before_first_content(apps):
    class Whitespace:
        async def stream(self, *args, **kwargs):
            yield {"kind": "text", "text": " \n"}
            await asyncio.sleep(.05)
            yield {"kind": "text", "text": "Здравствуйте"}
            yield {"kind": "usage", "input_tokens": 30, "output_tokens": 5}
    install(apps, Whitespace())
    response = await send(apps, await new_session(apps), "Привет")
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[-1]["state"] == "completed"
    assert events[-1]["metrics"]["ttft_ms"] >= 50


async def test_stalled_commit_acquire_is_bounded_and_releases_all_resources(apps, monkeypatch):
    session = await new_session(apps)
    original = apps.api.state.pool
    class StalledCommit:
        async def __aenter__(self):
            await asyncio.Event().wait()
        async def __aexit__(self, *args):
            pass
    class BrokenPool:
        def __init__(self):
            self.calls = 0
        def __getattr__(self, name):
            return getattr(original, name)
        def acquire(self, **kwargs):
            self.calls += 1
            return StalledCommit() if self.calls == 2 else original.acquire(**kwargs)
    monkeypatch.setattr(api, "FINALIZE_TIMEOUT_SECONDS", .05)
    apps.api.state.pool = BrokenPool()
    capacity = apps.api.state.parallel._value
    install(apps, Capture(["Сгенерировано"]))
    try:
        with pytest.raises(Exception):
            await asyncio.wait_for(send(apps, session, "Привет"), 1)
    finally:
        apps.api.state.pool = original
    assert apps.api.state.parallel._value == capacity
    history = (await apps.client.get(f"/sessions/{session}")).json()["messages"]
    assert not any(row["role"] == "assistant" for row in history)
    assert all(row["state"] == "failed" for row in history)
    install(apps, Capture(["Новый запрос выполнен"]))
    assert (await send(apps, session, "Привет")).status_code == 200


async def test_stalled_trace_export_does_not_hold_admission_or_session(apps, monkeypatch):
    session = await new_session(apps)
    gate = threading.Event()
    original = api.Trace.export
    def blocked_export(trace):
        gate.wait(2)  # fail-safe: the worker thread cannot outlive this test indefinitely
        return original(trace)
    monkeypatch.setattr(api, "FINALIZE_TIMEOUT_SECONDS", .05)
    monkeypatch.setattr(api.Trace, "export", blocked_export)
    capacity = apps.api.state.parallel._value
    install(apps, Capture(["Готовый ответ"]))
    try:
        with pytest.raises(Exception):
            await asyncio.wait_for(send(apps, session, "Привет"), 1)
        assert apps.api.state.parallel._value == capacity
    finally:
        gate.set()
        monkeypatch.setattr(api.Trace, "export", original)
    install(apps, Capture(["Следующий ответ"]))
    assert (await send(apps, session, "Привет")).status_code == 200


async def test_legacy_source_reply_is_preserved_in_audit_but_not_model_context(apps, store):
    marker = "LEGACY-REPLY-STALE-742"
    session = await new_session(apps)
    provider = Capture([marker, "Новая версия"])
    install(apps, provider)
    await send(apps, session, "Привет")
    await store.pool.execute("UPDATE agent.requests SET config=jsonb_set(config,'{source_hash}','\"legacy-source-revision\"'::jsonb) WHERE session_id=$1::uuid AND namespace=$2", session, store.namespace)
    await send(apps, session, "Продолжим")
    assert marker not in input_text(provider)
    history = (await apps.client.get(f"/sessions/{session}")).json()["messages"]
    assert any(marker in row["content"] for row in history)


async def test_same_source_baseline_candidate_switch_preserves_model_history(apps):
    marker = "SAME-SOURCE-HISTORY-461"
    session = await new_session(apps)
    baseline, candidate = Capture([marker]), Capture(["Контекст сохранён"])
    install(apps, baseline)
    apps.api.state.providers["candidate"] = candidate
    await send(apps, session, "Привет")
    response = await apps.client.post(f"/sessions/{session}/messages", headers={"X-Agent-Config": "candidate"}, json={"text": "Продолжим", "idempotency_key": uuid4().hex})
    response.raise_for_status()
    assert marker in input_text(candidate)


async def test_header_send_failure_before_generator_starts_releases_resources(apps, actor):
    session = UUID(await new_session(apps))
    provider = Capture(["Не должен быть сгенерирован"])
    install(apps, provider)
    request = Request({"type": "http", "app": apps.api, "headers": []})
    capacity = apps.api.state.parallel._value
    response = await api.message(session, Message(text="Привет", idempotency_key=uuid4().hex), request, actor, "", "")
    async def broken_send(message):
        raise RuntimeError("Injected response header send failure")
    async def receive():
        await asyncio.Event().wait()
    with pytest.raises(Exception):
        await response({"type": "http", "method": "POST", "path": "/", "asgi": {"version": "3.0", "spec_version": "2.3"}}, receive, broken_send)
    assert apps.api.state.parallel._value == capacity
    assert provider.inputs == []
    history = (await apps.client.get(f"/sessions/{session}")).json()["messages"]
    assert history and all(row["state"] == "cancelled" for row in history)
    assert not any(row["role"] == "assistant" for row in history)
    install(apps, Capture(["Восстановлено"]))
    assert (await send(apps, str(session), "Привет")).status_code == 200


async def test_body_send_failure_closes_upstream_before_releasing_resources(apps, actor):
    session = UUID(await new_session(apps))
    closed = asyncio.Event()
    class RetainedStream:
        def stream(self, *args, **kwargs):
            async def produce():
                try:
                    yield {"kind": "text", "text": "Частичный ответ"}
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            self.iterator = produce()  # strong reference prevents GC hiding a leak
            return self.iterator
    provider = RetainedStream()
    install(apps, provider)
    request = Request({"type": "http", "app": apps.api, "headers": []})
    capacity = apps.api.state.parallel._value
    response = await api.message(session, Message(text="Привет", idempotency_key=uuid4().hex), request, actor, "", "")
    original_release = response.release_resources
    async def release_after_close():
        assert closed.is_set(), "Provider must be closed before releasing owner lock/admission"
        await original_release()
    response.release_resources = release_after_close
    async def broken_send(message):
        if message["type"] == "http.response.body" and b'"event": "delta"' in message.get("body", b""):
            raise OSError("Injected body send failure")
    async def receive():
        await asyncio.Event().wait()
    with pytest.raises(Exception):
        await asyncio.wait_for(response({"type": "http", "method": "POST", "path": "/", "asgi": {"version": "3.0", "spec_version": "2.3"}}, receive, broken_send), 2)
    assert closed.is_set()
    assert provider.iterator.ag_frame is None
    assert response.body_iterator.ag_frame is None
    assert apps.api.state.parallel._value == capacity
    history = (await apps.client.get(f"/sessions/{session}")).json()["messages"]
    assert history and all(row["state"] == "cancelled" for row in history)
    assert not any(row["role"] == "assistant" for row in history)
    install(apps, Capture(["Восстановлено"]))
    assert (await send(apps, str(session), "Привет")).status_code == 200
