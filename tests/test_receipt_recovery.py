"""Crash-window recovery through real test DB and the separate ASGI business API."""
import json
import os
import time
from uuid import UUID, uuid4

import pytest

from nimbus.config import configuration
from nimbus.auth import Identity
from nimbus.contracts import confirmation_signature
from nimbus.tools import Tools
from nimbus.tracing import Trace


class OneAnswer:
    async def stream(self, *args, **kwargs):
        yield {"kind": "text", "text": "Новый вопрос принят"}
        yield {"kind": "usage", "input_tokens": 1, "output_tokens": 1}


async def proposal(apps, store, actor, *, description="Проверьте поиск"):
    response = await apps.client.post("/sessions")
    response.raise_for_status()
    session = UUID(response.json()["session_id"])
    tools = Tools(store.pool, apps.business, store.embeddings, actor, session, configuration(), Trace(uuid4(), configuration()), time.perf_counter() + 30)
    prepared = await tools.execute("prepare_ticket", {"service_id": "search", "subject": "Проблема поиска", "description": description, "priority": "P3"})
    return session, prepared


def business_headers(actor, payload, key, *, receipt_only=False):
    signed = payload | {"_receipt_only": True} if receipt_only else payload
    result = {"Authorization": "Bearer " + actor.token, "X-Test-Namespace": actor.namespace, "X-Admin-Token": os.environ["ADMIN_TOKEN"], "Idempotency-Key": key, "X-Confirmation": confirmation_signature(actor, signed)}
    if receipt_only:
        result["X-Receipt-Only"] = "true"
    return result


async def commit_without_local_ack(apps, store, actor, prepared, key="original-confirm"):
    payload = prepared["payload"] | {"proposal_id": prepared["proposal_id"]}
    # This is the exact durable state after domain commit but before the app's
    # following UPDATE agent.proposals. No process-local recovery data is used.
    response = await apps.business.post("/tickets", json=payload, headers=business_headers(actor, payload, key))
    response.raise_for_status()
    row = await store.pool.fetchrow("SELECT * FROM agent.proposals WHERE id=$1", UUID(prepared["proposal_id"]))
    assert row["state"] == "pending" and row["ticket_id"] is None
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 4
    return response.json()


async def supersede_by_new_text(apps, store, session, prepared):
    apps.api.state.providers["baseline"] = OneAnswer()
    response = await apps.client.post(f"/sessions/{session}/messages", json={"text": "Теперь у меня другой вопрос", "idempotency_key": uuid4().hex})
    response.raise_for_status()
    terminal = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")][-1]
    assert terminal["state"] == "completed"
    assert await store.pool.fetchval("SELECT state FROM agent.proposals WHERE id=$1", UUID(prepared["proposal_id"])) == "superseded"


@pytest.mark.parametrize("recovery_key", ["original-confirm", "new-recovery-key"])
async def test_crash_window_recovers_committed_ticket_after_new_turn(apps, store, actor, recovery_key):
    session, prepared = await proposal(apps, store, actor)
    committed = await commit_without_local_ack(apps, store, actor, prepared)
    await supersede_by_new_text(apps, store, session, prepared)
    # confirm constructs a new Tools instance from persisted state, just as a new
    # app process does after restart; it must recover, never issue a second write.
    response = await apps.client.post(f"/proposals/{prepared['proposal_id']}/confirm", json={"payload_hash": prepared["payload_hash"], "idempotency_key": recovery_key})
    assert response.status_code == 200, response.text
    assert response.json()["ticket_id"] == committed["ticket_id"]
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 4
    row = await store.pool.fetchrow("SELECT state,ticket_id FROM agent.proposals WHERE id=$1", UUID(prepared["proposal_id"]))
    assert row["state"] == "confirmed" and row["ticket_id"] == committed["ticket_id"]
    assert await store.pool.fetchval("SELECT count(*) FROM business.writes WHERE namespace=$1", store.namespace) == (1 if recovery_key == "original-confirm" else 2)


async def test_superseded_without_receipt_never_creates_ticket(apps, store, actor):
    session, prepared = await proposal(apps, store, actor)
    await supersede_by_new_text(apps, store, session, prepared)
    response = await apps.client.post(f"/proposals/{prepared['proposal_id']}/confirm", json={"payload_hash": prepared["payload_hash"], "idempotency_key": "uncommitted"})
    assert response.status_code == 409
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 3
    assert await store.pool.fetchval("SELECT count(*) FROM business.writes WHERE namespace=$1", store.namespace) == 0
    assert await store.pool.fetchval("SELECT state FROM agent.proposals WHERE id=$1", UUID(prepared["proposal_id"])) == "superseded"


@pytest.mark.parametrize("mode", ["stripped-receipt-header", "added-receipt-header", "unsigned"])
async def test_receipt_only_mode_is_bound_to_signature(apps, store, actor, mode):
    _, prepared = await proposal(apps, store, actor)
    payload = prepared["payload"] | {"proposal_id": prepared["proposal_id"]}
    headers = business_headers(actor, payload, "mode-test", receipt_only=mode != "added-receipt-header")
    if mode == "stripped-receipt-header":
        headers.pop("X-Receipt-Only")
    elif mode == "added-receipt-header":
        headers["X-Receipt-Only"] = "true"
    else:
        headers.pop("X-Confirmation")
    response = await apps.business.post("/tickets", json=payload, headers=headers)
    assert response.status_code == 403
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 3
    assert await store.pool.fetchval("SELECT count(*) FROM business.writes WHERE namespace=$1", store.namespace) == 0


async def test_recovery_requires_same_owner_and_payload(apps, store, actor):
    session, prepared = await proposal(apps, store, actor)
    await commit_without_local_ack(apps, store, actor, prepared)
    await supersede_by_new_text(apps, store, session, prepared)
    endpoint = f"/proposals/{prepared['proposal_id']}/confirm"
    response = await apps.client.post(endpoint, json={"payload_hash": "0" * 64, "idempotency_key": "bad-hash"})
    assert response.status_code == 409
    response = await apps.client.post(endpoint, json={"payload_hash": prepared["payload_hash"], "idempotency_key": "bad-owner"}, headers={"Authorization": "Bearer " + os.environ["BORIS_TOKEN"]})
    assert response.status_code == 404
    payload = prepared["payload"] | {"proposal_id": prepared["proposal_id"]}
    boris = Identity("boris", "borealis", "user", os.environ["BORIS_TOKEN"], store.namespace)
    # Even a correctly signed lookup for a different principal cannot find or
    # create a receipt owned by Alice.
    response = await apps.business.post("/tickets", json=payload, headers=business_headers(boris, payload, "foreign-owner", receipt_only=True))
    assert response.status_code == 409
    headers = business_headers(actor, payload, "foreign-signature", receipt_only=True)
    headers["Authorization"] = "Bearer " + boris.token
    response = await apps.business.post("/tickets", json=payload, headers=headers)
    assert response.status_code == 403
    # Correctly signed content mutations must not alias an existing receipt.
    payload["subject"] = "Другая проблема"
    for key in ["original-confirm", "mutated-content"]:
        response = await apps.business.post("/tickets", json=payload, headers=business_headers(actor, payload, key, receipt_only=True))
        assert response.status_code == 409
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 4
    assert await store.pool.fetchval("SELECT count(*) FROM business.writes WHERE namespace=$1", store.namespace) == 1


@pytest.mark.parametrize("superseded", [False, True])
async def test_key_from_another_proposal_cannot_recover_or_create(apps, store, actor, superseded):
    _, first = await proposal(apps, store, actor)
    await commit_without_local_ack(apps, store, actor, first, key="shared-key")
    session, second = await proposal(apps, store, actor, description="Другая проблема с поиском")
    if superseded:
        await supersede_by_new_text(apps, store, session, second)
    response = await apps.client.post(f"/proposals/{second['proposal_id']}/confirm", json={"payload_hash": second["payload_hash"], "idempotency_key": "shared-key"})
    assert response.status_code == 409
    assert await store.pool.fetchval("SELECT count(*) FROM business.tickets WHERE namespace=$1", store.namespace) == 4
    assert await store.pool.fetchval("SELECT count(*) FROM business.writes WHERE namespace=$1", store.namespace) == 1
    assert not await store.pool.fetchval("SELECT EXISTS(SELECT 1 FROM business.confirmations WHERE namespace=$1 AND proposal_id=$2)", store.namespace, UUID(second["proposal_id"]))
