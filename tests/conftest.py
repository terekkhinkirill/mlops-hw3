import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import numpy as np
import pytest
import pytest_asyncio

from nimbus.auth import Identity
from nimbus.config import configuration
from nimbus.db import open_pool
from nimbus.retrieval import seed_documents


def pytest_configure():
    path = Path(__file__).resolve().parents[1] / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key, value)
    for user in ["ALICE", "ANTON", "BORIS", "OLGA"]:
        os.environ.setdefault(user + "_TOKEN", "offline-test-" + user)
    os.environ.setdefault("ADMIN_TOKEN", "offline-test-admin")
    os.environ.setdefault("CONFIRMATION_SECRET", "offline-test-confirmation-secret")
    if "DATABASE_URL" not in os.environ:
        password = os.environ.get("POSTGRES_PASSWORD", "nimbus")
        os.environ["DATABASE_URL"] = f"postgresql://nimbus:{password}@127.0.0.1:5433/nimbus"


class FakeEmbeddings:
    """Deterministic fixture; never used for real evaluation or load runs."""
    async def encode(self, texts):
        output = []
        for text in texts:
            data = np.frombuffer(hashlib.shake_256(text.encode()).digest(4096), dtype=np.uint32).astype(np.float32)
            data = data / np.linalg.norm(data)
            output.append(data)
        return output


@pytest.fixture(autouse=True)
def no_external_http(monkeypatch):
    original = httpx.AsyncClient.send
    async def guarded(self, request, **kwargs):
        if not isinstance(self._transport, (httpx.MockTransport, httpx.ASGITransport)):
            raise AssertionError("Offline tests cannot call a real HTTP provider")
        return await original(self, request, **kwargs)
    monkeypatch.setattr(httpx.AsyncClient, "send", guarded)


@pytest_asyncio.fixture
async def store():
    pool = await open_pool()
    namespace = "test-unit-" + uuid4().hex
    embeddings = FakeEmbeddings()
    await seed_documents(pool, embeddings, configuration(), namespace)
    yield SimpleNamespace(pool=pool, namespace=namespace, embeddings=embeddings)
    await pool.close()


@pytest.fixture
def actor(store):
    return Identity("alice", "aurora", "user", os.environ["ALICE_TOKEN"], store.namespace)


@pytest_asyncio.fixture
async def apps(store, monkeypatch, tmp_path):
    from nimbus import api, domain
    from nimbus.retrieval import Embeddings
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setenv("DOMAIN_URL", "http://domain")
    monkeypatch.setattr(Embeddings, "encode", FakeEmbeddings.encode)
    monkeypatch.setattr(api, "setup_tracing", lambda: SimpleNamespace(shutdown=lambda: None))
    async def no_recovery(pool):
        # Unit ASGI instances must not modify requests of the live deployment.
        pass
    monkeypatch.setattr(api, "recover_interrupted_requests", no_recovery)
    async with domain.lifespan(domain.app):
        await domain.seed_business(domain.app.state.pool, store.namespace)
        async with api.lifespan(api.app):
            old_client = api.app.state.http
            business_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=domain.app, raise_app_exceptions=False), base_url="http://domain")
            api.app.state.http = business_client
            client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://agent", headers={"Authorization": "Bearer " + os.environ["ALICE_TOKEN"], "X-Test-Namespace": store.namespace, "X-Admin-Token": os.environ["ADMIN_TOKEN"]})
            yield SimpleNamespace(client=client, api=api.app, domain=domain.app, business=business_client)
            await client.aclose()
            await business_client.aclose()
            await old_client.aclose()
