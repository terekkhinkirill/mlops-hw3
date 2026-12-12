import json
import os

import asyncpg
from pgvector.asyncpg import register_vector

from nimbus.config import ROOT


def memory_lock_key(namespace, owner):
    return f"memory-owner:{namespace}:{owner}"


def memory_namespace_lock_key(namespace):
    return f"memory-namespace:{namespace}"


async def open_pool():
    url = os.getenv("DATABASE_URL", "postgresql://nimbus:nimbus@localhost:5433/nimbus")
    # Serialize initial migration across the two independently started services.
    connection = await asyncpg.connect(url)
    try:
        await connection.execute("SELECT pg_advisory_lock(76391923)")
        await connection.execute((ROOT / "nimbus/schema.sql").read_text())
    finally:
        await connection.close()

    async def initialize(conn):
        await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        await register_vector(conn)

    return await asyncpg.create_pool(url, min_size=2, max_size=24, init=initialize, command_timeout=30)


async def take_fault(pool, namespace, name):
    if not namespace.startswith("test-"):
        return False
    value = await pool.fetchval(
        "UPDATE agent.faults SET remaining=remaining-1 WHERE namespace=$1 AND name=$2 AND remaining>0 RETURNING remaining",
        namespace, name,
    )
    return value is not None
