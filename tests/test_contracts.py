import os

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from nimbus.auth import Identity, authenticate
from nimbus.config import configuration
from nimbus.contracts import Empty, TicketContent, confirmation_signature
from nimbus.retrieval import chunk_text, rank_fusion
from nimbus.tracing import safe


@pytest.mark.parametrize("token", ["", "garbage", "another-user-token"])
def test_invalid_authentication(token):
    with pytest.raises(HTTPException) as exc:
        authenticate(token)
    assert exc.value.status_code == 401


def test_identity_cannot_be_overridden_by_model():
    with pytest.raises(ValidationError):
        Empty.model_validate({"tenant_id": "borealis"})
    with pytest.raises(ValidationError):
        TicketContent(service_id="shell", subject="s", description="x")


def test_config_has_exactly_one_substantive_difference():
    baseline, candidate = configuration("baseline"), configuration("candidate")
    changed = {key for key in baseline if baseline[key] != candidate[key]}
    assert changed == {"version", "retrieval", "config_hash"}


def test_confirmation_is_bound_to_owner_namespace_and_content():
    alice = Identity("alice", "aurora", "user", "opaque")
    boris = Identity("boris", "borealis", "user", "opaque")
    first = confirmation_signature(alice, {"description": "first"})
    assert first != confirmation_signature(alice, {"description": "changed"})
    assert first != confirmation_signature(boris, {"description": "first"})


def test_chunks_are_bounded_and_cover_text():
    text = "abcdefghij" * 100
    chunks = chunk_text(text, 120, 20)
    assert all(len(chunk) <= 120 for chunk in chunks)
    assert chunks[0] == text[:120]
    with pytest.raises(ValueError):
        chunk_text(text, 10, 10)


def test_fusion_rewards_agreement_without_duplicating_chunks():
    a = {"document_id": "a", "version": 1, "chunk_id": 0}
    b = {"document_id": "b", "version": 1, "chunk_id": 0}
    result = rank_fusion([a, b], [b])
    assert result[0]["document_id"] == "b"
    assert len(result) == 2


def test_trace_redacts_real_credentials(monkeypatch):
    monkeypatch.setenv("ALICE_TOKEN", "private-test-token-123456")
    result = safe({"authorization": "Bearer private-test-token-123456", "message": "value private-test-token-123456", "input_tokens": 30})
    assert "private-test-token-123456" not in str(result)
    assert result["input_tokens"] == 30


def test_identity_diagnostics_hide_access_token():
    actor = Identity("alice", "aurora", "user", "do-not-print-access-token")
    assert "do-not-print-access-token" not in repr(actor)
    assert actor.token == "do-not-print-access-token"
