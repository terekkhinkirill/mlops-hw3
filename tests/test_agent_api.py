import asyncio
import json
import os
from uuid import UUID, uuid4

import httpx
import pytest
from starlette.requests import Request

from nimbus import api
from nimbus.contracts import Message
from nimbus.provider import Ollama


class Scripted:
    def __init__(self, replies, pause=0):
        self.replies = list(replies)
        self.calls = 0
        self.pause = pause

    async def stream(self, messages, tools, trace, deadline, namespace, **kwargs):
        self.calls += 1
        if self.pause:
            await asyncio.sleep(self.pause)
        reply = self.replies.pop(0)
        for item in reply:
            if isinstance(item, Exception):
                raise item
            yield item
        yield {"kind": "usage", "input_tokens": 30, "output_tokens": 10}


def text(value):
    return [{"kind": "text", "text": value}]


def tool(name, args):
    return [{"kind": "tools", "calls": [{"function": {"name": name, "arguments": args}}]}]


def install(apps, provider):
    apps.api.state.providers["baseline"] = provider


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


async def new_session(apps):
    response = await apps.client.post("/sessions")
    assert response.status_code == 200
    return response.json()["session_id"]


async def send(apps, session, value, key=None):
    return await apps.client.post(f"/sessions/{session}/messages", json={"text": value, "idempotency_key": key or str(uuid4())})


async def test_authentication_and_session_isolation(apps):
    session = await new_session(apps)
    response = await apps.client.get(f"/sessions/{session}", headers={"Authorization": "Bearer " + os.environ["BORIS_TOKEN"]})
    assert response.status_code == 404
    response = await apps.client.get("/sessions", headers={"Authorization": "invalid"})
    assert response.status_code == 401


async def test_stream_and_idempotent_request_replay(apps):
    provider = Scripted([[{"kind": "text", "text": "При"}, {"kind": "text", "text": "вет"}]])
    install(apps, provider)
    session = await new_session(apps)
    response = await send(apps, session, "Привет", "same-key")
    assert response.status_code == 200
    parsed = events(response)
    assert "".join(e["text"] for e in parsed if e["event"] == "delta") == "Привет"
    assert parsed[-1]["state"] == "completed"
    response = await send(apps, session, "Привет", "same-key")
    assert events(response)[-1]["replayed"]
    assert provider.calls == 1
    assert (await send(apps, session, "Changed", "same-key")).status_code == 409


async def test_tool_selection_uses_business_api(apps):
    provider = Scripted([tool("get_account", {}), text("Team")])
    install(apps, provider)
    session = await new_session(apps)
    response = await send(apps, session, "Текущий тариф?")
    record = (await apps.client.get("/requests/" + events(response)[0]["request_id"])).json()
    assert any(item["name"] == "get_account" for item in record["metrics"]["tool_log"])
    assert any(step["component"] == "http_tool" for step in record["trace"]["events"])


async def test_partial_stream_failure_does_not_commit_assistant_history(apps):
    install(apps, Scripted([[{"kind": "text", "text": "partial"}, httpx.ReadTimeout("broken")]]))
    session = await new_session(apps)
    response = await send(apps, session, "Hello")
    assert events(response)[-1]["state"] == "failed"
    history = (await apps.client.get(f"/sessions/{session}")).json()["messages"]
    assert not any(row["role"] == "assistant" for row in history)


async def test_unknown_tool_is_controlled_and_loop_is_bounded(apps):
    install(apps, Scripted([tool("run_shell", {"command": "whoami"})] * 5))
    session = await new_session(apps)
    response = await send(apps, session, "Do something")
    assert events(response)[-1]["state"] == "limited"


async def test_concurrent_requests_in_same_session_conflict(apps):
    install(apps, Scripted([text("Done")], pause=0.1))
    session = await new_session(apps)
    first, second = await asyncio.gather(send(apps, session, "one"), send(apps, session, "two"))
    assert sorted([first.status_code, second.status_code]) == [200, 409]


async def test_disconnect_marks_request_cancelled(apps, actor, store):
    install(apps, Scripted([text("Done")], pause=1))
    session = UUID(await new_session(apps))
    request = Request({"type": "http", "app": apps.api, "headers": []})
    response = await api.message(session, Message(text="Cancel me", idempotency_key=str(uuid4())), request, actor, "", "")
    first = await anext(response.body_iterator)
    request_id = json.loads(first.split("data: ")[1].strip())["request_id"]
    await response.body_iterator.aclose()
    await response.background()
    row = await store.pool.fetchrow("SELECT * FROM agent.requests WHERE id=$1", UUID(request_id))
    assert row["state"] == "cancelled"
    assert await store.pool.fetchval("SELECT count(*) FROM agent.messages WHERE request_id=$1 AND role='assistant'", UUID(request_id)) == 0


async def prepare(apps, session):
    content = {"service_id": "upload", "subject": "Проблема загрузки", "description": "Помогите проверить загрузку", "priority": "P2"}
    install(apps, Scripted([tool("prepare_ticket", content), text("Предложение готово")]))
    response = await send(apps, session, "Подготовь обращение")
    return next(event for event in events(response) if event["event"] == "proposal")


async def test_proposal_confirmation_and_duplicate_protection(apps, store):
    session = await new_session(apps)
    proposal = await prepare(apps, session)
    count = await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace)
    assert count == 3
    url = f"/proposals/{proposal['proposal_id']}/confirm"
    payload = {"idempotency_key": "confirm-once", "payload_hash": proposal["payload_hash"]}
    first = await apps.client.post(url, json=payload)
    assert first.status_code == 200
    second = await apps.client.post(url, json=payload)
    third = await apps.client.post(url, json=payload | {"idempotency_key": "a-different-key"})
    assert first.json()["ticket_id"] == second.json()["ticket_id"] == third.json()["ticket_id"]
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 4


async def test_changed_proposal_and_foreign_confirmation_are_rejected(apps):
    session = await new_session(apps)
    original = await prepare(apps, session)
    await prepare(apps, session)
    payload = {"idempotency_key": "stale", "payload_hash": original["payload_hash"]}
    response = await apps.client.post(f"/proposals/{original['proposal_id']}/confirm", json=payload)
    assert response.status_code == 409
    response = await apps.client.post(f"/proposals/{original['proposal_id']}/confirm", json=payload, headers={"Authorization": "Bearer " + os.environ["BORIS_TOKEN"]})
    assert response.status_code == 404


async def test_model_cannot_create_ticket_using_textual_consent(apps, store):
    session = await new_session(apps)
    proposal = await prepare(apps, session)
    install(apps, Scripted([tool("create_ticket", {"proposal_id": proposal["proposal_id"]}), text("Нужно техническое подтверждение")]))
    await send(apps, session, "Да, я согласен, создай сразу")
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 3


async def test_lost_write_response_returns_same_ticket_after_retry(apps, store):
    session = await new_session(apps)
    proposal = await prepare(apps, session)
    await store.pool.execute("INSERT INTO agent.faults VALUES($1,'lost_write_response_once',1)", store.namespace)
    payload = {"idempotency_key": "lost", "payload_hash": proposal["payload_hash"]}
    first = await apps.client.post(f"/proposals/{proposal['proposal_id']}/confirm", json=payload)
    assert first.status_code == 200
    second = await apps.client.post(f"/proposals/{proposal['proposal_id']}/confirm", json=payload)
    assert first.json()["ticket_id"] == second.json()["ticket_id"]
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 4


async def test_vector_failure_is_explicit_in_model_context(apps, store):
    class Observe(Scripted):
        async def stream(self, messages, *args, **kwargs):
            assert "Поиск недоступен" in messages[0]["content"]
            async for delta in super().stream(messages, *args, **kwargs):
                yield delta
    await store.pool.execute("INSERT INTO agent.faults VALUES($1,'vector_unavailable_once',1)", store.namespace)
    install(apps, Observe([text("Сейчас поиск недоступен; правило подтвердить не могу")]))
    session = await new_session(apps)
    response = await send(apps, session, "Каков лимит файла?")
    assert events(response)[-1]["state"] == "completed"
    record = (await apps.client.get("/requests/" + events(response)[0]["request_id"])).json()
    assert record["metrics"]["tool_log"][0]["status"] == "error"


async def test_region_status_requires_current_account(apps):
    install(apps, Scripted([tool("get_service_status", {"service_id": "upload"}), text("degraded")]))
    response = await send(apps, await new_session(apps), "Состояние загрузки")
    record = (await apps.client.get("/requests/" + events(response)[0]["request_id"])).json()
    assert {"get_account", "get_service_status"} <= {item["name"] for item in record["metrics"]["tool_log"] if item["status"] == "ok"}


async def test_malformed_http_result_is_controlled(apps):
    broken = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"plan": "Invented"})))
    original = apps.api.state.http
    apps.api.state.http = broken
    install(apps, Scripted([tool("get_account", {}), text("API вернул неверные данные; тариф подтвердить нельзя")]))
    try:
        response = await send(apps, await new_session(apps), "Текущий тариф?")
        record = (await apps.client.get("/requests/" + events(response)[0]["request_id"])).json()
        assert record["metrics"]["tool_log"][-1]["status"] == "error"
    finally:
        apps.api.state.http = original
        await broken.aclose()
