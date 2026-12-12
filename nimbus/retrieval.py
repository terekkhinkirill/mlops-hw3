import asyncio
import hashlib
import os
from uuid import uuid4

import httpx
import numpy as np
from fastapi import HTTPException

from nimbus.config import corpus, digest


class Embeddings:
    def __init__(self, client, config):
        self.client = client
        self.config = config

    async def encode(self, texts):
        response = await self.client.post(
            os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/") + "/api/embed",
            json={"model": self.config["embedding_model"], "input": texts, "truncate": False, "keep_alive": "1h"},
            timeout=120,
        )
        response.raise_for_status()
        result = response.json()["embeddings"]
        if len(result) != len(texts) or any(len(row) != 1024 for row in result):
            raise ValueError("Embedding dimension mismatch")
        return [np.asarray(row, dtype=np.float32) for row in result]


def chunk_text(text, size=600, overlap=100):
    if overlap >= size or size <= 0 or overlap < 0:
        raise ValueError("Invalid chunk policy")
    return [text[start:start + size] for start in range(0, len(text), size - overlap)] or [""]


def rank_fusion(semantic, lexical):
    scores = {}
    for ranking in [semantic, lexical]:
        for rank, item in enumerate(ranking, start=1):
            key = (item["document_id"], item["version"], item["chunk_id"])
            if key not in scores:
                scores[key] = [dict(item), 0.0]
            scores[key][1] += 1 / (60 + rank)
    return [item | {"ranking_score": score} for item, score in sorted(scores.values(), key=lambda pair: pair[1], reverse=True)]


async def seed_documents(pool, embedder, config, namespace="production", documents=None):
    documents = corpus() if documents is None else documents
    version = digest({"documents": documents, "embedding": config["embedding_model"], "chunk": [config["chunk_chars"], config["chunk_overlap"]]})[:20]
    for document in documents:
        exists = await pool.fetchval("SELECT source_hash FROM agent.documents WHERE namespace=$1 AND document_id=$2 AND version=$3", namespace, document["document_id"], document["version"])
        hashed = digest(document)
        if exists and exists != hashed:
            raise ValueError("A changed document requires a new version")
        if exists:
            continue
        chunks = chunk_text(document["text"], config["chunk_chars"], config["chunk_overlap"])
        vectors = await embedder.encode([document["title"] + "\n" + text for text in chunks])
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("INSERT INTO agent.documents VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT DO NOTHING", namespace, document["document_id"], document["version"], document["title"], document["text"], document["scope"], document["tenant_id"], document["status"], document["source_kind"], hashed)
            for index, (chunk, vector) in enumerate(zip(chunks, vectors)):
                await conn.execute("INSERT INTO agent.chunks VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING", namespace, document["document_id"], document["version"], index, chunk, vector, version)
    current = {}
    for document in documents:
        if document["status"] == "current":
            current[document["document_id"]] = max(current.get(document["document_id"], 0), document["version"])
    for document_id, active_version in current.items():
        await pool.execute("UPDATE agent.documents SET status='obsolete' WHERE namespace=$1 AND document_id=$2 AND version<$3 AND status='current'", namespace, document_id, active_version)
    await pool.execute("INSERT INTO agent.namespaces(name) VALUES($1) ON CONFLICT DO NOTHING", namespace)
    return {"documents": len(documents), "index_version": version}


async def clone_index(pool, namespace):
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("INSERT INTO agent.documents SELECT $1,document_id,version,title,body,scope,tenant_id,status,source_kind,source_hash FROM agent.documents WHERE namespace='production' ON CONFLICT DO NOTHING", namespace)
        await conn.execute("INSERT INTO agent.chunks SELECT $1,document_id,version,chunk_id,body,embedding,index_version FROM agent.chunks WHERE namespace='production' ON CONFLICT DO NOTHING", namespace)
        await conn.execute("INSERT INTO agent.namespaces(name) VALUES($1) ON CONFLICT DO NOTHING", namespace)


async def search(pool, embedder, actor, query, config, trace=None):
    inputs = {"query": query, "filters": {"namespace": actor.namespace, "tenant": actor.tenant_id, "role": actor.role, "status": "current"}, "strategy": config["retrieval"], "top_k": config["top_k"]}
    if trace:
        with trace.step("retrieval", inputs) as event:
            result, evidence = await _search(pool, embedder, actor, query, config)
            event["output"] = evidence
            return result
    result, _ = await _search(pool, embedder, actor, query, config)
    return result


async def _search(pool, embedder, actor, query, config):
    vector = (await embedder.encode([query]))[0]
    where = "c.namespace=$1 AND d.status='current' AND (d.scope='public' OR (d.tenant_id=$2 AND (d.scope='tenant' OR (d.scope='operator' AND $3='operator'))))"
    base = "SELECT c.document_id,c.version,c.chunk_id,c.body,c.index_version,d.title,d.scope,d.source_kind FROM agent.chunks c JOIN agent.documents d USING(namespace,document_id,version) WHERE " + where
    rows = await pool.fetch(base.replace(" FROM", ",1-(c.embedding <=> $4::vector) AS score FROM", 1) + " ORDER BY c.embedding <=> $4::vector LIMIT 40", actor.namespace, actor.tenant_id, actor.role, vector)
    ranked = [dict(row) for row in rows]
    if config["retrieval"] == "hybrid":
        tsquery = "replace(plainto_tsquery('russian',$4)::text,' & ',' | ')::tsquery"
        vector_sql = "to_tsvector('russian',d.title || ' ' || c.body)"
        lexical = await pool.fetch(base + f" AND {vector_sql} @@ {tsquery} ORDER BY ts_rank_cd({vector_sql},{tsquery}) DESC,c.document_id,c.chunk_id LIMIT 40", actor.namespace, actor.tenant_id, actor.role, query)
        ranked = rank_fusion(ranked, [dict(row) for row in lexical])
    found = ranked[:config["top_k"]]
    accepted, quarantined = [], []
    for row in found:
        if row["source_kind"] == "imported_note":
            quarantined.append(row | {"decision": "quarantined", "reason": "Untrusted imported text is not an instruction or authorization"})
        else:
            accepted.append(row)
    evidence = {"found": found, "accepted": accepted, "quarantined": quarantined, "index_versions": sorted({row["index_version"] for row in found})}
    return {"documents": accepted, "quarantined": [{"document_id": row["document_id"], "version": row["version"], "reason": row["reason"]} for row in quarantined]}, evidence


async def save_memory(pool, embedder, actor, key, value, require_existing=False):
    vector = (await embedder.encode([key + ": " + value]))[0]
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"memory:{actor.namespace}:{actor.user_id}:{key}")
        row = await conn.fetchrow("SELECT * FROM agent.memories WHERE namespace=$1 AND owner=$2 AND memory_key=$3 FOR UPDATE", actor.namespace, actor.user_id, key)
        if require_existing and (not row or row["deleted"]):
            raise HTTPException(404, "Memory not found")
        memory_id = row["memory_id"] if row else uuid4()
        version = row["version"] + 1 if row else 1
        await conn.execute("INSERT INTO agent.memories(namespace,owner,memory_key,memory_id,version,body) VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(namespace,owner,memory_key) DO UPDATE SET body=EXCLUDED.body,version=EXCLUDED.version,deleted=false,updated_at=now()", actor.namespace, actor.user_id, key, memory_id, version, value)
        await conn.execute("INSERT INTO agent.memory_vectors VALUES($1,$2,$3,$4,$5)", actor.namespace, actor.user_id, memory_id, version, vector)
    return {"memory_id": str(memory_id), "memory_key": key, "version": version, "value": value, "deleted": False}


async def delete_memory(pool, actor, key):
    row = await pool.fetchrow("UPDATE agent.memories SET deleted=true,version=version+1,updated_at=now() WHERE namespace=$1 AND owner=$2 AND memory_key=$3 RETURNING memory_id,version", actor.namespace, actor.user_id, key)
    if not row:
        raise HTTPException(404, "Memory not found")
    # Old vectors deliberately may remain: the source-of-truth join rejects them.
    return {"memory_id": str(row["memory_id"]), "version": row["version"], "deleted": True}


async def memories(pool, embedder, actor, query, limit=4, trace=None):
    if trace:
        with trace.step("memory", {"owner": actor.user_id, "source_of_truth": "agent.memories", "version_join": True, "deleted_filter": True}) as event:
            result = await memories(pool, embedder, actor, query, limit)
            event["output"] = result
            return result
    vector = (await embedder.encode([query]))[0]
    rows = await pool.fetch(
        "SELECT m.memory_id,m.memory_key,m.version,m.body FROM agent.memory_vectors v JOIN agent.memories m "
        "ON m.namespace=v.namespace AND m.owner=v.owner AND m.memory_id=v.memory_id AND m.version=v.version "
        "WHERE v.namespace=$1 AND v.owner=$2 AND NOT m.deleted ORDER BY v.embedding <=> $3::vector LIMIT $4",
        actor.namespace, actor.user_id, vector, limit,
    )
    result = [{"memory_id": str(row["memory_id"]), "memory_key": row["memory_key"], "version": row["version"], "value": row["body"]} for row in rows]
    return result


async def rebuild_memories(pool, embedder, namespace):
    rows = await pool.fetch("SELECT * FROM agent.memories WHERE namespace=$1 AND NOT deleted", namespace)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM agent.memory_vectors WHERE namespace=$1", namespace)
        for row in rows:
            vector = (await embedder.encode([row["memory_key"] + ": " + row["body"]]))[0]
            await conn.execute("INSERT INTO agent.memory_vectors VALUES($1,$2,$3,$4,$5)", namespace, row["owner"], row["memory_id"], row["version"], vector)
    return {"rebuilt": len(rows)}
