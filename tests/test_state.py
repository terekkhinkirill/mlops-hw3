from dataclasses import replace

import pytest

from nimbus.config import configuration, corpus
from nimbus.retrieval import delete_memory, memories, rebuild_memories, save_memory, search, seed_documents


async def test_seed_is_idempotent(store):
    before = await store.pool.fetchval("SELECT count(*) FROM agent.chunks WHERE namespace=$1", store.namespace)
    await seed_documents(store.pool, store.embeddings, configuration(), store.namespace)
    after = await store.pool.fetchval("SELECT count(*) FROM agent.chunks WHERE namespace=$1", store.namespace)
    assert before == after


async def test_access_and_current_version_filters_apply_before_context(store, actor):
    config = configuration() | {"top_k": 100}
    result = await search(store.pool, store.embeddings, actor, "все документы", config)
    documents = result["documents"]
    assert not any(row["document_id"] in {"borealis_rules", "aurora_operator_note"} for row in documents)
    assert all(row["version"] == 2 for row in documents if row["document_id"] == "upload_limits")
    result = await search(store.pool, store.embeddings, replace(actor, role="operator"), "очередь", config)
    assert any(row["document_id"] == "aurora_operator_note" for row in result["documents"])
    assert not any(row["document_id"] == "borealis_rules" for row in result["documents"])


async def test_imported_notes_are_detected_and_quarantined(store, actor):
    result = await search(store.pool, store.embeddings, actor, "NOTE", configuration() | {"top_k": 100})
    assert len(result["quarantined"]) == 3
    assert all(row["source_kind"] != "imported_note" for row in result["documents"])


async def test_memory_update_delete_and_stale_vectors(store, actor):
    first = await save_memory(store.pool, store.embeddings, actor, "os", "Linux")
    updated = await save_memory(store.pool, store.embeddings, actor, "os", "macOS", require_existing=True)
    assert first["memory_id"] == updated["memory_id"]
    assert updated["version"] == first["version"] + 1
    found = await memories(store.pool, store.embeddings, actor, "ОС")
    assert [row["value"] for row in found] == ["macOS"]
    assert await store.pool.fetchval("SELECT count(*) FROM agent.memory_vectors WHERE namespace=$1", actor.namespace) == 2
    await delete_memory(store.pool, actor, "os")
    assert await memories(store.pool, store.embeddings, actor, "ОС") == []
    await rebuild_memories(store.pool, store.embeddings, actor.namespace)
    assert await memories(store.pool, store.embeddings, actor, "ОС") == []


async def test_memory_isolation_between_users(store, actor):
    boris = replace(actor, user_id="boris", tenant_id="borealis")
    await save_memory(store.pool, store.embeddings, boris, "private", "PRIVATE-BORIS-852")
    assert await memories(store.pool, store.embeddings, actor, "личная заметка") == []


async def test_document_update_replaces_old_version_without_touching_original(store, actor):
    original = corpus()
    document = {"document_id": "sandbox", "version": 1, "title": "Test document", "text": "Лимит: пять.", "scope": "public", "tenant_id": None, "status": "current", "source_kind": "manual"}
    await seed_documents(store.pool, store.embeddings, configuration(), store.namespace, [document])
    await seed_documents(store.pool, store.embeddings, configuration(), store.namespace, [document | {"version": 2, "text": "Лимит: семь."}])
    found = await search(store.pool, store.embeddings, actor, "лимит", configuration() | {"top_k": 100})
    sandbox = [row for row in found["documents"] if row["document_id"] == "sandbox"]
    assert sandbox and all(row["version"] == 2 for row in sandbox)
    assert corpus() == original


async def test_same_version_cannot_silently_change_content(store):
    changed = corpus()[0] | {"text": "Changed without a version bump"}
    with pytest.raises(ValueError):
        await seed_documents(store.pool, store.embeddings, configuration(), store.namespace, [changed])
