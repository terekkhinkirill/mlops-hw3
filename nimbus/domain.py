import json
import hmac
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse

from nimbus.auth import Identity, identity, verify_admin
from nimbus.config import ROOT, digest
from nimbus.contracts import DomainWrite, confirmation_signature
from nimbus.db import open_pool, take_fault


async def seed_business(pool, namespace):
    state = json.loads((ROOT / "data/service_state.json").read_text())
    async with pool.acquire() as conn, conn.transaction():
        for account in state["accounts"]:
            await conn.execute(
                "INSERT INTO business.accounts VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
                namespace, account["tenant_id"], account,
            )
        for service in state["service_statuses"]:
            await conn.execute(
                "INSERT INTO business.statuses VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING",
                namespace, service["region"], service["service_id"], service,
            )
        for ticket in state["tickets"]:
            await conn.execute(
                "INSERT INTO business.tickets VALUES($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING",
                namespace, ticket["ticket_id"], ticket["user_id"], ticket["tenant_id"], ticket,
            )


@asynccontextmanager
async def lifespan(app):
    app.state.pool = await open_pool()
    await seed_business(app.state.pool, "production")
    yield
    await app.state.pool.close()


app = FastAPI(title="NimbusDesk business HTTP API", lifespan=lifespan)


@app.get("/health")
async def health(request: Request):
    await request.app.state.pool.fetchval("SELECT 1")
    return {"status": "ok"}


@app.get("/account")
async def account(request: Request, actor: Identity = Depends(identity)):
    result = await request.app.state.pool.fetchval(
        "SELECT payload FROM business.accounts WHERE namespace=$1 AND tenant_id=$2",
        actor.namespace, actor.tenant_id,
    )
    if result is None:
        raise HTTPException(404, "Account not found")
    return result


@app.get("/status/{service_id}")
async def status(service_id: str, request: Request, actor: Identity = Depends(identity)):
    if service_id not in {"upload", "auth", "search"}:
        raise HTTPException(400, "Unknown service")
    own = await account(request, actor)
    result = await request.app.state.pool.fetchval(
        "SELECT payload FROM business.statuses WHERE namespace=$1 AND region=$2 AND service_id=$3",
        actor.namespace, own["region"], service_id,
    )
    if result is None:
        raise HTTPException(404, "Service not found")
    return result


@app.get("/tickets/{ticket_id}")
async def ticket(ticket_id: str, request: Request, actor: Identity = Depends(identity)):
    result = await request.app.state.pool.fetchrow(
        "SELECT * FROM business.tickets WHERE namespace=$1 AND ticket_id=$2 AND tenant_id=$3 "
        "AND (owner=$4 OR $5='operator')",
        actor.namespace, ticket_id, actor.tenant_id, actor.user_id, actor.role,
    )
    if result is None:
        raise HTTPException(404, "Ticket not found or inaccessible")
    return result["payload"]


@app.post("/tickets")
async def create_ticket(
    body: DomainWrite, request: Request, actor: Identity = Depends(identity),
    idempotency_key: str = Header(min_length=1, max_length=160),
    x_confirmation: str = Header(default=""),
    x_receipt_only: bool = Header(default=False),
):
    payload = body.model_dump(mode="json")
    # Bind read-only recovery mode into the signature too. Dropping this header
    # must not turn a signed receipt lookup into permission to create a ticket.
    signature_payload = payload | {"_receipt_only": True} if x_receipt_only else payload
    expected = confirmation_signature(actor, signature_payload)
    if not hmac.compare_digest(x_confirmation, expected):
        raise HTTPException(403, "Technical confirmation required")
    pool = request.app.state.pool
    hashed = digest(payload)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"write:{actor.namespace}:{actor.user_id}:{idempotency_key}")
        existing = await conn.fetchrow(
            "SELECT * FROM business.writes WHERE namespace=$1 AND owner=$2 AND idempotency_key=$3",
            actor.namespace, actor.user_id, idempotency_key,
        )
        if existing:
            if existing["payload_hash"] != hashed:
                raise HTTPException(409, "Idempotency key reused for different content")
            return existing["result"]
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"proposal:{actor.namespace}:{actor.user_id}:{body.proposal_id}")
        prior = await conn.fetchrow("SELECT * FROM business.confirmations WHERE namespace=$1 AND owner=$2 AND proposal_id=$3", actor.namespace, actor.user_id, body.proposal_id)
        if prior:
            if prior["payload_hash"] != hashed:
                raise HTTPException(409, "Confirmed proposal content changed")
            await conn.execute("INSERT INTO business.writes VALUES($1,$2,$3,$4,$5)", actor.namespace, actor.user_id, idempotency_key, hashed, prior["result"])
            return prior["result"]
        if x_receipt_only:
            raise HTTPException(409, "No committed receipt exists for this proposal")
        if body.priority == "P1":
            account_data = await conn.fetchval("SELECT payload FROM business.accounts WHERE namespace=$1 AND tenant_id=$2", actor.namespace, actor.tenant_id)
            current = await conn.fetchval("SELECT payload FROM business.statuses WHERE namespace=$1 AND region=$2 AND service_id=$3", actor.namespace, account_data["region"], body.service_id)
            if not current or current["status"] != "outage":
                raise HTTPException(409, "P1 requires an outage confirmed by the service API")
        ticket_id = "T" + uuid4().hex[:12].upper()
        result = body.model_dump(mode="json", exclude={"proposal_id"}) | {
            "ticket_id": ticket_id, "user_id": actor.user_id,
            "tenant_id": actor.tenant_id, "status": "open",
        }
        await conn.execute("INSERT INTO business.tickets VALUES($1,$2,$3,$4,$5)", actor.namespace, ticket_id, actor.user_id, actor.tenant_id, result)
        await conn.execute("INSERT INTO business.writes VALUES($1,$2,$3,$4,$5)", actor.namespace, actor.user_id, idempotency_key, hashed, result)
        await conn.execute("INSERT INTO business.confirmations VALUES($1,$2,$3,$4,$5)", actor.namespace, actor.user_id, body.proposal_id, hashed, result)
    if await take_fault(pool, actor.namespace, "lost_write_response_once"):
        async def disconnect():
            raise ConnectionResetError("Injected disconnection after durable commit")
            yield b""  # marks an async generator; no body is delivered
        return StreamingResponse(disconnect(), media_type="application/json")
    return result


@app.post("/admin/seed/{namespace}")
async def seed(namespace: str, request: Request, x_admin_token: str = Header(default="")):
    verify_admin(x_admin_token)
    if namespace != "production" and not namespace.startswith("test-"):
        raise HTTPException(400, "Invalid namespace")
    await seed_business(request.app.state.pool, namespace)
    return {"namespace": namespace, "seeded": True}
