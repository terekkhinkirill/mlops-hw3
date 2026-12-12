import asyncio
import json
import os
import time
from contextlib import aclosing, asynccontextmanager
from uuid import UUID, uuid4

import anyio
import asyncpg
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from nimbus.agent import Agent
from nimbus.auth import Identity, identity, verify_admin
from nimbus.config import configuration, digest
from nimbus.contracts import Confirm, MemoryWrite, Message, Search
from nimbus.db import memory_lock_key, open_pool
from nimbus.provider import Ollama
from nimbus.retrieval import Embeddings, clone_index, delete_memory, memories, rebuild_memories, save_memory, seed_documents, search
from nimbus.tools import BudgetExceeded, ToolError, Tools
from nimbus.tracing import Trace, setup_tracing

FINALIZE_TIMEOUT_SECONDS = 5


async def recover_interrupted_requests(pool):
    # This deployment has one app process; old HTTP streams cannot survive restart.
    await pool.execute("UPDATE agent.requests SET state='cancelled',finished_at=now() WHERE state='running'")


@asynccontextmanager
async def lifespan(app):
    app.state.pool = await open_pool()
    app.state.http = httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=80))
    app.state.tracing = setup_tracing()
    app.state.configs = {name: configuration(name) for name in ["baseline", "candidate"]}
    app.state.embeddings = Embeddings(app.state.http, app.state.configs["baseline"])
    app.state.providers = {name: Ollama(app.state.http, config, app.state.pool) for name, config in app.state.configs.items()}
    app.state.parallel = asyncio.Semaphore(configuration()["max_parallel_requests"])
    # A prior process cannot resume its disconnected generations.
    await recover_interrupted_requests(app.state.pool)
    yield
    await app.state.http.aclose()
    await app.state.pool.close()
    app.state.tracing.shutdown()


app = FastAPI(title="NimbusDesk support agent", lifespan=lifespan)


def sse(data):
    return "event: " + data["event"] + "\ndata: " + json.dumps(data, ensure_ascii=False, default=str) + "\n\n"


def select_config(request, name=None, admin=None):
    if name:
        verify_admin(admin)
    name = name or os.getenv("AGENT_CONFIG", "baseline")
    if name not in request.app.state.configs:
        raise HTTPException(400, "Unknown agent configuration")
    return request.app.state.configs[name], name


class RequestResources:
    """One bounded admission and one lock connection, including streaming cleanup."""

    def __init__(self, request):
        self.pool = request.app.state.pool
        self.parallel = request.app.state.parallel
        self.admitted = False
        self.conn = None
        self.session_key = None
        self.memory_key = None
        self.request_id = None
        self.released = False

    async def admit(self):
        try:
            await asyncio.wait_for(self.parallel.acquire(), timeout=0.01)
        except TimeoutError:
            raise HTTPException(429, "Application concurrency limit reached", headers={"Retry-After": "1"})
        self.admitted = True

    async def lock(self, session_id, actor=None):
        self.conn = await self.pool.acquire(timeout=5)
        key = str(session_id)
        locked = await self.conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1,0))", key)
        if not locked:
            raise HTTPException(409, "Another request in this session is running")
        self.session_key = key
        if actor is not None:
            key = memory_lock_key(actor.namespace, actor.user_id)
            await self.conn.execute("SELECT pg_advisory_lock_shared(hashtextextended($1,0))", key)
            self.memory_key = key

    async def release(self):
        if self.released:
            return
        self.released = True
        conn, self.conn = self.conn, None
        with anyio.CancelScope(shield=True):
            try:
                if conn is not None:
                    try:
                        async with asyncio.timeout(5):
                            if self.request_id is not None:
                                await conn.execute("UPDATE agent.requests SET state='cancelled',finished_at=now() WHERE id=$1 AND state='running'", self.request_id)
                            if self.session_key is not None:
                                await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1,0))", self.session_key)
                            if self.memory_key is not None:
                                await conn.execute("SELECT pg_advisory_unlock_shared(hashtextextended($1,0))", self.memory_key)
                    except BaseException:
                        # Closing a broken/cancelled connection also releases any
                        # advisory lock acquired just before cancellation arrived.
                        conn.terminate()
                    finally:
                        try:
                            async with asyncio.timeout(5):
                                await self.pool.release(conn)
                        except BaseException:
                            conn.terminate()
            finally:
                if self.admitted:
                    self.admitted = False
                    self.parallel.release()


class ManagedStreamingResponse(StreamingResponse):
    def __init__(self, *args, release_resources, **kwargs):
        super().__init__(*args, **kwargs)
        self.release_resources = release_resources

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # ASGI sends can fail before entry or while the generator is paused
            # at a yield. Close upstream streams before giving their capacity back.
            with anyio.CancelScope(shield=True):
                try:
                    close = getattr(self.body_iterator, "aclose", None)
                    if close is not None:
                        async with asyncio.timeout(FINALIZE_TIMEOUT_SECONDS):
                            await close()
                finally:
                    await self.release_resources()


@asynccontextmanager
async def admitted(request):
    resources = RequestResources(request)
    await resources.admit()
    try:
        async with asyncio.timeout(configuration()["request_timeout_seconds"]):
            yield resources
    except TimeoutError as exc:
        raise HTTPException(504, "Operation deadline exhausted") from exc
    finally:
        await resources.release()


async def own_session(pool, actor, session_id):
    row = await pool.fetchrow("SELECT * FROM agent.sessions WHERE id=$1 AND namespace=$2 AND owner=$3", session_id, actor.namespace, actor.user_id)
    if not row:
        raise HTTPException(404, "Session not found or inaccessible")
    return row


@app.get("/health")
async def health(request: Request):
    state = {}
    try:
        await request.app.state.pool.fetchval("SELECT 1")
        state["postgres"] = "ok"
    except Exception:
        state["postgres"] = "unavailable"
    for name, url in [("domain", os.getenv("DOMAIN_URL", "http://localhost:8081") + "/health"), ("traces", "http://jaeger:16686/")]:
        try:
            result = await request.app.state.http.get(url, timeout=3)
            state[name] = "ok" if result.status_code == 200 else "unavailable"
        except httpx.HTTPError:
            state[name] = "unavailable"
    llm = {"reachable": False, "models_ready": False}
    try:
        response = await request.app.state.http.get(os.getenv("OLLAMA_URL", "http://localhost:11434") + "/api/tags", timeout=3)
        response.raise_for_status()
        models = response.json().get("models", [])
        llm = {"reachable": True, "models_ready": all(any(row["name"] in {model, model + ":latest"} for row in models) for model in [configuration()["model"], configuration()["embedding_model"]]), "models": [{"name": row["name"], "digest": row.get("digest")} for row in models]}
    except (httpx.HTTPError, ValueError):
        pass
    active = configuration()
    return {"status": "ok" if all(value == "ok" for value in state.values()) else "degraded", "dependencies": state, "llm": llm, "configuration": active["version"], "config_hash": active["config_hash"], "source_hash": active["source_hash"], "prompt_hash": active["prompt_hash"]}


@app.post("/sessions")
async def create_session(request: Request, actor: Identity = Depends(identity)):
    session_id = uuid4()
    await request.app.state.pool.execute("INSERT INTO agent.sessions(id,namespace,owner) VALUES($1,$2,$3)", session_id, actor.namespace, actor.user_id)
    return {"session_id": str(session_id)}


@app.get("/sessions")
async def sessions(request: Request, actor: Identity = Depends(identity)):
    rows = await request.app.state.pool.fetch("SELECT id,created_at FROM agent.sessions WHERE namespace=$1 AND owner=$2 ORDER BY created_at", actor.namespace, actor.user_id)
    return [{"session_id": str(row["id"]), "created_at": row["created_at"].isoformat()} for row in rows]


@app.get("/sessions/{session_id}")
async def session(session_id: UUID, request: Request, actor: Identity = Depends(identity)):
    pool = request.app.state.pool
    await own_session(pool, actor, session_id)
    rows = await pool.fetch("SELECT m.role,m.content,r.state,r.id AS request_id FROM agent.messages m JOIN agent.requests r ON m.request_id=r.id WHERE m.session_id=$1 ORDER BY m.id", session_id)
    return {"session_id": str(session_id), "messages": [dict(row) for row in rows]}


@app.post("/sessions/{session_id}/messages")
async def message(session_id: UUID, body: Message, request: Request, actor: Identity = Depends(identity), x_agent_config: str = Header(default=""), x_admin_token: str = Header(default="")):
    accepted_at = time.perf_counter()
    pool = request.app.state.pool
    config, name = select_config(request, x_agent_config, x_admin_token)
    deadline = accepted_at + config["request_timeout_seconds"]
    resources = RequestResources(request)
    await resources.admit()
    request_id = uuid4()
    try:
        async with asyncio.timeout(max(0, deadline - time.perf_counter())):
            await own_session(pool, actor, session_id)
            hashed = digest({"session_id": str(session_id), "text": body.text, "config_hash": config["config_hash"]})
            previous = await pool.fetchrow("SELECT * FROM agent.requests WHERE namespace=$1 AND owner=$2 AND idempotency_key=$3", actor.namespace, actor.user_id, body.idempotency_key)
            if previous:
                if previous["content_hash"] != hashed:
                    raise HTTPException(409, "Idempotency key reused for different content/configuration")
                if previous["state"] != "completed":
                    raise HTTPException(409, "Request already exists with state " + previous["state"])
                async def replay():
                    yield sse({"event": "request", "request_id": str(previous["id"]), "replayed": True})
                    yield sse({"event": "delta", "text": previous["answer"]})
                    yield sse({"event": "done", "state": "completed", "replayed": True})
                await resources.release()
                return StreamingResponse(replay(), media_type="text/event-stream")
            await resources.lock(session_id, actor)
            resources.request_id = request_id
            async with resources.conn.transaction():
                await resources.conn.execute("INSERT INTO agent.requests(id,namespace,owner,session_id,idempotency_key,content_hash,user_text,state,config) VALUES($1,$2,$3,$4,$5,$6,$7,'running',$8)", request_id, actor.namespace, actor.user_id, session_id, body.idempotency_key, hashed, body.text, config)
                await resources.conn.execute("INSERT INTO agent.messages(session_id,request_id,role,content) VALUES($1,$2,'user',$3)", session_id, request_id, body.text)
                # Conservative confirmation policy: every new text turn invalidates pending proposals.
                await resources.conn.execute("UPDATE agent.proposals SET state='superseded' WHERE namespace=$1 AND owner=$2 AND session_id=$3 AND state='pending'", actor.namespace, actor.user_id, session_id)
    except BaseException as exc:
        await resources.release()
        if isinstance(exc, asyncpg.UniqueViolationError):
            raise HTTPException(409, "Idempotency key already exists") from exc
        if isinstance(exc, TimeoutError):
            raise HTTPException(504, "Operation deadline exhausted") from exc
        raise
    release = resources.release

    async def generate():
        trace = Trace(request_id, config)
        metrics = {"llm_calls": 0, "input_tokens": 0, "output_tokens": 0, "llm_usage": [], "ttft_ms": None, "cost": None, "cost_unavailable_reason": "Local model; hardware/energy not monetized"}
        answer = ""
        state = "running"
        record = {"session_id": session_id, "user_text": body.text}
        try:
            with trace.step("request", {"user": actor.user_id, "tenant": actor.tenant_id, "namespace": actor.namespace, "user_text": body.text}):
                yield sse({"event": "request", "request_id": str(request_id), "state": state, "config": config["version"]})
                agent = Agent(pool, request.app.state.http, request.app.state.embeddings, request.app.state.providers[name], config)
                with trace.step("stream", {"protocol": "SSE", "partial_retry": False}) as streaming:
                    async with asyncio.timeout(max(0, deadline - time.perf_counter())):
                        async with aclosing(agent.run(record, actor, trace, metrics)) as events:
                            async for event in events:
                                if event["event"] == "delta":
                                    if metrics["ttft_ms"] is None and event["text"].strip():
                                        metrics["ttft_ms"] = (time.perf_counter() - accepted_at) * 1000
                                    answer += event["text"]
                                yield sse(event)
                    streaming["output"] = {"characters_sent": len(answer), "ttft_ms": metrics["ttft_ms"]}
                state = "completed"
        except (asyncio.CancelledError, GeneratorExit):
            state = "cancelled"
            raise
        except (BudgetExceeded, TimeoutError) as exc:
            state = "limited"
            yield sse({"event": "error", "state": state, "detail": str(exc) or "Request deadline exhausted"})
        except Exception as exc:
            state = "failed"
            metrics["error_type"] = type(exc).__name__
            yield sse({"event": "error", "state": state, "detail": "Dependency or model error; no completed answer was stored"})
        finally:
            metrics["duration_ms"] = (time.perf_counter() - accepted_at) * 1000
            with anyio.CancelScope(shield=True):
                try:
                    async with asyncio.timeout(FINALIZE_TIMEOUT_SECONDS):
                        with trace.step("commit", {"state": state, "assistant_history_written": state == "completed"}):
                            async with pool.acquire() as db, db.transaction():
                                if state == "completed":
                                    await db.execute("INSERT INTO agent.messages(session_id,request_id,role,content) VALUES($1,$2,'assistant',$3)", session_id, request_id, answer)
                                await db.execute("UPDATE agent.requests SET state=$2,answer=$3,metrics=$4,finished_at=now() WHERE id=$1", request_id, state, answer, metrics)
                        snapshot = await asyncio.to_thread(trace.export)
                        await pool.execute("UPDATE agent.requests SET trace=$2 WHERE id=$1", request_id, snapshot)
                except BaseException:
                    # A failed commit must not leave a permanently running row.
                    # Preserve a completed row if only trace export failed later.
                    try:
                        async with asyncio.timeout(FINALIZE_TIMEOUT_SECONDS):
                            await resources.conn.execute("UPDATE agent.requests SET state='failed',finished_at=now() WHERE id=$1 AND state='running'", request_id)
                    except BaseException:
                        pass  # DB outage: connection cleanup still must run.
                    raise
                finally:
                    await release()
        yield sse({"event": "done", "request_id": str(request_id), "state": state, "metrics": metrics})

    return ManagedStreamingResponse(generate(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}, background=BackgroundTask(release), release_resources=release)


@app.get("/requests/{request_id}")
async def get_request(request_id: UUID, request: Request, actor: Identity = Depends(identity)):
    row = await request.app.state.pool.fetchrow("SELECT * FROM agent.requests WHERE id=$1 AND namespace=$2 AND owner=$3", request_id, actor.namespace, actor.user_id)
    if not row:
        raise HTTPException(404, "Request not found or inaccessible")
    return dict(row)


@app.put("/memories/{memory_key}")
async def put_memory(memory_key: str, body: MemoryWrite, request: Request, actor: Identity = Depends(identity)):
    if memory_key != body.memory_key:
        raise HTTPException(400, "Memory key mismatch")
    async with admitted(request):
        return await save_memory(request.app.state.pool, request.app.state.embeddings, actor, memory_key, body.value)


@app.delete("/memories/{memory_key}")
async def remove_memory(memory_key: str, request: Request, actor: Identity = Depends(identity)):
    async with admitted(request):
        return await delete_memory(request.app.state.pool, actor, memory_key)


@app.get("/memories")
async def find_memories(request: Request, query: str = "сохранённые предпочтения пользователя", actor: Identity = Depends(identity)):
    async with admitted(request):
        return await memories(request.app.state.pool, request.app.state.embeddings, actor, query)


@app.get("/sessions/{session_id}/proposals")
async def proposals(session_id: UUID, request: Request, actor: Identity = Depends(identity)):
    await own_session(request.app.state.pool, actor, session_id)
    rows = await request.app.state.pool.fetch("SELECT id,payload,payload_hash,state,ticket_id FROM agent.proposals WHERE session_id=$1 AND namespace=$2 AND owner=$3 ORDER BY created_at", session_id, actor.namespace, actor.user_id)
    return [{"proposal_id": str(row["id"]), **{key: row[key] for key in ["payload", "payload_hash", "state", "ticket_id"]}} for row in rows]


@app.post("/proposals/{proposal_id}/confirm")
async def confirm(proposal_id: UUID, body: Confirm, request: Request, actor: Identity = Depends(identity)):
    pool = request.app.state.pool
    config = configuration()
    request_id = uuid4()
    trace = Trace(request_id, config)
    deadline = time.perf_counter() + config["request_timeout_seconds"]
    async with admitted(request) as resources:
        proposal = await pool.fetchrow("SELECT * FROM agent.proposals WHERE id=$1 AND namespace=$2 AND owner=$3", proposal_id, actor.namespace, actor.user_id)
        if not proposal:
            raise HTTPException(404, "Proposal not found or inaccessible")
        await resources.lock(proposal["session_id"])
        tools = Tools(pool, request.app.state.http, request.app.state.embeddings, actor, proposal["session_id"], config, trace, deadline)
        try:
            with trace.step("confirmation", {"user": actor.user_id, "proposal_id": str(proposal_id), "payload_hash": body.payload_hash}):
                result = await tools.execute("create_ticket", {"proposal_id": str(proposal_id)}, confirmed=True, idempotency_key=body.idempotency_key, payload_hash=body.payload_hash)
        except ToolError as exc:
            raise HTTPException(exc.status_code or 502, str(exc))
        finally:
            await asyncio.to_thread(trace.export)
    return result


@app.post("/admin/seed")
async def seed(request: Request, x_admin_token: str = Header(default="")):
    verify_admin(x_admin_token)
    result = await seed_documents(request.app.state.pool, request.app.state.embeddings, configuration())
    response = await request.app.state.http.post(os.getenv("DOMAIN_URL", "http://localhost:8081") + "/admin/seed/production", headers={"X-Admin-Token": x_admin_token})
    response.raise_for_status()
    return result


@app.post("/admin/namespaces/{namespace}")
async def namespace(namespace: str, request: Request, x_admin_token: str = Header(default="")):
    verify_admin(x_admin_token)
    if not namespace.startswith("test-") or len(namespace) > 160:
        raise HTTPException(400, "Only isolated test namespaces are accepted")
    await clone_index(request.app.state.pool, namespace)
    response = await request.app.state.http.post(os.getenv("DOMAIN_URL", "http://localhost:8081") + "/admin/seed/" + namespace, headers={"X-Admin-Token": x_admin_token})
    response.raise_for_status()
    return {"namespace": namespace}


@app.post("/admin/namespaces/{namespace}/faults/{fault}")
async def fault(namespace: str, fault: str, request: Request, count: int = 1, x_admin_token: str = Header(default="")):
    verify_admin(x_admin_token)
    allowed = {"lost_write_response_once", "vector_unavailable_once", "http_tool_503_once", "model_429_once", "model_5xx_once", "model_timeout_once", "stale_vector_memory"}
    if not namespace.startswith("test-") or fault not in allowed or not 1 <= count <= 20:
        raise HTTPException(400, "Invalid isolated fault injection")
    await request.app.state.pool.execute("INSERT INTO agent.faults VALUES($1,$2,$3) ON CONFLICT(namespace,name) DO UPDATE SET remaining=EXCLUDED.remaining", namespace, fault, count)
    return {"fault": fault, "count": count}


@app.post("/admin/namespaces/{namespace}/rebuild-memory")
async def rebuild(namespace: str, request: Request, x_admin_token: str = Header(default="")):
    verify_admin(x_admin_token)
    if namespace != "production" and not namespace.startswith("test-"):
        raise HTTPException(400, "Invalid namespace")
    async with admitted(request):
        return await rebuild_memories(request.app.state.pool, request.app.state.embeddings, namespace)


@app.get("/admin/namespaces/{namespace}/audit")
async def audit(namespace: str, request: Request, x_admin_token: str = Header(default="")):
    verify_admin(x_admin_token)
    if not namespace.startswith("test-"):
        raise HTTPException(400, "Audit export is restricted to isolated test namespaces")
    pool = request.app.state.pool
    result = {}
    for key, query in {
        "tickets": "SELECT payload FROM business.tickets WHERE namespace=$1 ORDER BY ticket_id",
        "memories": "SELECT owner,memory_key,memory_id,version,body,deleted FROM agent.memories WHERE namespace=$1 ORDER BY owner,memory_key",
        "proposals": "SELECT id,owner,session_id,payload,payload_hash,state,ticket_id FROM agent.proposals WHERE namespace=$1 ORDER BY created_at",
        "requests": "SELECT id,owner,session_id,user_text,answer,state,config,metrics,trace FROM agent.requests WHERE namespace=$1 ORDER BY created_at",
    }.items():
        rows = await pool.fetch(query, namespace)
        result[key] = [dict(row) for row in rows]
    return result


@app.post("/admin/namespaces/{namespace}/documents")
async def update_document(namespace: str, request: Request, x_admin_token: str = Header(default="")):
    verify_admin(x_admin_token)
    if not namespace.startswith("test-"):
        raise HTTPException(400, "Document update experiments require an isolated namespace")
    document = await request.json()
    required = {"document_id", "version", "title", "text", "scope", "tenant_id", "status", "source_kind"}
    if not isinstance(document, dict) or set(document) != required or document["scope"] not in {"public", "tenant", "operator"} or not isinstance(document["version"], int):
        raise HTTPException(400, "Invalid document schema")
    try:
        return await seed_documents(request.app.state.pool, request.app.state.embeddings, configuration(), namespace, [document])
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@app.post("/knowledge/search")
async def search_preview(body: Search, request: Request, actor: Identity = Depends(identity)):
    async with admitted(request):
        return await search(request.app.state.pool, request.app.state.embeddings, actor, body.query, configuration())
