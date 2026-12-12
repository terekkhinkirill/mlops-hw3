import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from judge import cache_key, normalized


def test_fabricated_proposal_id_cannot_alias_real_proposal():
    real = 'proposal 12345678-1234-1234-1234-123456789abc; answer 12345678-1234-1234-1234-123456789abc'
    fabricated = 'proposal 12345678-1234-1234-1234-123456789abc; answer aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
    assert normalized(real) != normalized(fabricated)
    assert cache_key(real, {"version": "v4"}) != cache_key(fabricated, {"version": "v4"})


def test_cache_key_binds_prompt_and_model_revision():
    method = {"model": "local", "digest": "old", "prompt_sha256": "a"}
    assert cache_key("same answer", method) != cache_key("same answer", method | {"digest": "new"})
    assert cache_key("same answer", method) != cache_key("same answer", method | {"prompt_sha256": "b"})
    assert cache_key("same answer", method) == cache_key("same answer", method.copy())
