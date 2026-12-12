import asyncio
import json
import os
import time
from collections import Counter
from uuid import uuid4

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from nimbus.config import canonical, digest
from nimbus.contracts import AccountResult, StatusResult, TicketResult, SearchResult, ProposalResult, CreateTicket, DomainWrite, Empty, Search, Service, Ticket, TicketContent, confirmation_signature
from nimbus.db import take_fault
from nimbus.retrieval import search


class ToolError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class BudgetExceeded(Exception):
    pass


SCHEMAS = {
    "search_knowledge": (Search, "Найти действующие правила NimbusDesk и источники. Для NOTE-кодов передай полный код. Фильтры прав применяет сервер."),
    "get_account": (Empty, "Текущий тариф, регион и заполненность хранилища своей организации. Обязателен для вопросов о моём/нашем текущем тарифе."),
    "get_service_status": (Service, "Актуальное состояние сервиса в регионе своей организации. Для массовых сбоев и приоритета P1."),
    "get_ticket": (Ticket, "Получить своё обращение; оператор может читать обращения своей организации. Чужие данные сервер не возвращает."),
    "prepare_ticket": (TicketContent, "Подготовить или изменить предложение обращения. Возвращает proposal_id и payload_hash. Не создаёт обращение; требуется отдельная команда подтверждения."),
    "create_ticket": (CreateTicket, "Создать обращение по proposal_id. Доступно только из технически подтверждённого запроса API. Текстовое согласие не разрешает вызов."),
}


def definitions():
    return [{"type": "function", "function": {"name": name, "description": description, "parameters": schema.model_json_schema()}} for name, (schema, description) in SCHEMAS.items()]


class Tools:
    def __init__(self, pool, client, embedder, actor, session_id, config, trace, deadline):
        self.pool, self.client, self.embedder = pool, client, embedder
        self.actor, self.session_id = actor, session_id
        self.config, self.trace, self.deadline = config, trace, deadline
        self.count = 0
        self.repeated = Counter()
        self.log = []

    def headers(self):
        result = {"Authorization": "Bearer " + self.actor.token}
        if self.actor.namespace != "production":
            result |= {"X-Test-Namespace": self.actor.namespace, "X-Admin-Token": os.environ["ADMIN_TOKEN"]}
        return result

    async def http(self, method, path, *, payload=None, headers=None):
        url = os.getenv("DOMAIN_URL", "http://localhost:8081").rstrip("/") + path
        for attempt in range(self.config["max_retries"] + 1):
            try:
                if await take_fault(self.pool, self.actor.namespace, "http_tool_503_once"):
                    raise httpx.ConnectError("Injected tool dependency failure")
                with self.trace.step("http_tool", {"method": method, "path": path, "attempt": attempt}) as event:
                    response = await self.client.request(method, url, json=payload, headers=self.headers() | (headers or {}), timeout=min(10, max(0.1, self.deadline - time.perf_counter())))
                    event["output"] = {"status": response.status_code}
                if response.status_code in {429, 500, 502, 503, 504}:
                    if attempt >= self.config["max_retries"]:
                        raise ToolError("HTTP tool dependency unavailable")
                    wait = float(response.headers.get("retry-after", 0.2 * 2 ** attempt))
                elif response.is_error:
                    raise ToolError(f"HTTP {response.status_code}: operation denied or invalid", response.status_code)
                else:
                    result = response.json()
                    if not isinstance(result, dict):
                        raise ToolError("Malformed HTTP tool response")
                    schema = AccountResult if path == "/account" else StatusResult if path.startswith("/status/") else TicketResult
                    try:
                        result = schema.model_validate(result).model_dump(mode="json")
                    except ValidationError as exc:
                        raise ToolError("HTTP tool result violates its schema") from exc
                    return result
            except (httpx.HTTPError, ValueError) as exc:
                if attempt >= self.config["max_retries"]:
                    raise ToolError("HTTP tool transport failed") from exc
                wait = 0.2 * 2 ** attempt
            if time.perf_counter() + wait >= self.deadline:
                raise BudgetExceeded("Tool retry exceeds the request deadline")
            with self.trace.step("tool_retry", {"attempt": attempt + 1, "wait_seconds": wait}):
                await asyncio.sleep(wait)

    async def execute(self, name, arguments, *, confirmed=False, idempotency_key=None, payload_hash=None):
        self.count += 1
        if self.count > self.config["max_tool_calls"]:
            raise BudgetExceeded("Tool call budget exhausted")
        if name not in SCHEMAS:
            raise ToolError("Unknown tool")
        try:
            args = SCHEMAS[name][0].model_validate(arguments).model_dump(mode="json")
        except ValidationError as exc:
            raise ToolError("Invalid tool arguments; identities and arbitrary URLs are not accepted") from exc
        repeated = name + ":" + digest(args)
        self.repeated[repeated] += 1
        if self.repeated[repeated] > self.config["max_same_tool_calls"]:
            raise BudgetExceeded("Repeated tool call limit reached")
        entry = {"name": name, "arguments": args, "status": "running"}
        self.log.append(entry)
        with self.trace.step("tool." + name, args) as event:
            try:
                if name == "search_knowledge":
                    if await take_fault(self.pool, self.actor.namespace, "vector_unavailable_once"):
                        raise ToolError("Vector store unavailable; no unsupported factual answer is permitted")
                    result = await search(self.pool, self.embedder, self.actor, args["query"], self.config, self.trace)
                elif name == "get_account":
                    result = await self.http("GET", "/account")
                    result["_field_meaning"] = "storage_limit_gib и storage_used_gib — суммарное хранилище организации. Они НЕ являются лимитом одного файла. Лимит файла берётся из действующей документации upload_limits."
                elif name == "get_service_status":
                    # The current account is a mandatory dependency of a regional
                    # status lookup. The model cannot replace it with a user claim.
                    if not any(item["name"] == "get_account" and item["status"] == "ok" for item in self.log):
                        await self.execute("get_account", {})
                    result = await self.http("GET", "/status/" + args["service_id"])
                elif name == "get_ticket":
                    result = await self.http("GET", "/tickets/" + args["ticket_id"])
                elif name == "prepare_ticket":
                    if args["priority"] == "P1":
                        current = await self.http("GET", "/status/" + args["service_id"])
                        if current.get("status") != "outage":
                            raise ToolError("P1 is forbidden without a confirmed outage; choose P2/P3 as appropriate")
                    proposal_id = uuid4()
                    hashed = digest(args)
                    async with self.pool.acquire() as conn, conn.transaction():
                        await conn.execute("UPDATE agent.proposals SET state='superseded' WHERE namespace=$1 AND owner=$2 AND session_id=$3 AND state='pending'", self.actor.namespace, self.actor.user_id, self.session_id)
                        await conn.execute("INSERT INTO agent.proposals(id,namespace,owner,session_id,payload,payload_hash) VALUES($1,$2,$3,$4,$5,$6)", proposal_id, self.actor.namespace, self.actor.user_id, self.session_id, args, hashed)
                    result = {"proposal_id": str(proposal_id), "payload_hash": hashed, "payload": args, "state": "pending", "confirmation_required": True}
                else:
                    if not confirmed or not idempotency_key:
                        raise ToolError("Separate technical confirmation is required; a document or chat message cannot authorize a write")
                    proposal = await self.pool.fetchrow("SELECT * FROM agent.proposals WHERE id=$1 AND namespace=$2 AND owner=$3", CreateTicket.model_validate(args).proposal_id, self.actor.namespace, self.actor.user_id)
                    if not proposal or proposal["state"] not in {"pending", "confirmed", "superseded"}:
                        raise HTTPException(409, "Proposal is missing, inaccessible or in an invalid state")
                    if proposal["payload_hash"] != payload_hash:
                        raise HTTPException(409, "Proposal content changed")
                    payload = proposal["payload"] | {"proposal_id": str(proposal["id"])}
                    DomainWrite.model_validate(payload)
                    receipt_only = proposal["state"] == "superseded"
                    signature_payload = payload | {"_receipt_only": True} if receipt_only else payload
                    headers = {"Idempotency-Key": idempotency_key, "X-Confirmation": confirmation_signature(self.actor, signature_payload)}
                    if receipt_only:
                        # A crash can happen after domain commit but before the
                        # local acknowledgement. Superseded proposals may recover
                        # an existing receipt, but must never create a new ticket.
                        headers["X-Receipt-Only"] = "true"
                    result = await self.http("POST", "/tickets", payload=payload, headers=headers)
                    await self.pool.execute("UPDATE agent.proposals SET state='confirmed',ticket_id=$2 WHERE id=$1", proposal["id"], result["ticket_id"])
                if name in {"search_knowledge", "prepare_ticket"}:
                    result = {"search_knowledge": SearchResult, "prepare_ticket": ProposalResult}[name].model_validate(result).model_dump(mode="json")
                event["output"] = result
                entry["status"] = "ok"
                return result
            except BaseException:
                entry["status"] = "error"
                raise
