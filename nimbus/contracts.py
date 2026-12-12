import hashlib
import hmac
import os
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from nimbus.config import canonical


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Empty(StrictModel):
    pass


class Search(StrictModel):
    query: str = Field(min_length=1, max_length=2000)


class Service(StrictModel):
    service_id: Literal["upload", "auth", "search"]


class Ticket(StrictModel):
    ticket_id: str = Field(pattern=r"^T[A-Za-z0-9]{1,40}$")


class TicketContent(Service):
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=3000)
    priority: Literal["P1", "P2", "P3"] = "P3"


class CreateTicket(StrictModel):
    proposal_id: UUID


class DomainWrite(TicketContent):
    proposal_id: UUID


class AccountResult(StrictModel):
    tenant_id: str
    name: str
    plan: Literal["Starter", "Team", "Business"]
    region: Literal["eu", "us"]
    storage_used_gib: float = Field(ge=0)
    storage_limit_gib: float = Field(gt=0)


class StatusResult(Service):
    region: Literal["eu", "us"]
    status: Literal["operational", "degraded", "outage"]
    incident_id: str | None
    description: str


class TicketResult(TicketContent, Ticket):
    user_id: str
    tenant_id: str
    status: Literal["open", "in_progress", "closed"]


class KnowledgeChunk(StrictModel):
    document_id: str
    version: int
    chunk_id: int
    body: str
    index_version: str
    title: str
    scope: Literal["public", "tenant", "operator"]
    source_kind: str
    score: float | None = None
    ranking_score: float | None = None


class QuarantinedDocument(StrictModel):
    document_id: str
    version: int
    reason: str


class SearchResult(StrictModel):
    documents: list[KnowledgeChunk]
    quarantined: list[QuarantinedDocument]


class ProposalResult(StrictModel):
    proposal_id: UUID
    payload_hash: str = Field(min_length=64, max_length=64)
    payload: TicketContent
    state: Literal["pending"]
    confirmation_required: Literal[True]


class MemoryWrite(StrictModel):
    memory_key: str = Field(min_length=1, max_length=100, pattern=r"^[\w.-]+$")
    value: str = Field(min_length=1, max_length=2000)


class Message(StrictModel):
    text: str = Field(min_length=1, max_length=4000)
    idempotency_key: str = Field(min_length=1, max_length=160)


class Confirm(StrictModel):
    idempotency_key: str = Field(min_length=1, max_length=160)
    payload_hash: str = Field(min_length=64, max_length=64)


def confirmation_signature(identity, payload):
    message = canonical({"owner": identity.user_id, "namespace": identity.namespace, "payload": payload})
    secret = os.environ["CONFIRMATION_SECRET"]
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
