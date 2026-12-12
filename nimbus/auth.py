import hmac
import json
import os
from dataclasses import dataclass, field

from fastapi import Header, HTTPException

from nimbus.config import ROOT

IDENTITIES = json.loads((ROOT / "data/service_state.json").read_text())["identities"]


@dataclass(frozen=True)
class Identity:
    user_id: str
    tenant_id: str
    role: str
    token: str = field(repr=False)
    namespace: str = "production"


def authenticate(token, namespace="production"):
    for row in IDENTITIES:
        expected = os.getenv(row["user_id"].upper() + "_TOKEN", "")
        if expected and hmac.compare_digest(token, expected):
            return Identity(**row, token=token, namespace=namespace)
    raise HTTPException(401, "Invalid access token", headers={"WWW-Authenticate": "Bearer"})


def verify_admin(token):
    expected = os.getenv("ADMIN_TOKEN", "")
    if not expected or not token or not hmac.compare_digest(token, expected):
        raise HTTPException(403, "Administrative token required")


async def identity(
    authorization: str = Header(default=""),
    x_test_namespace: str = Header(default="production"),
    x_admin_token: str = Header(default=""),
):
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"})
    if x_test_namespace != "production":
        verify_admin(x_admin_token)
        if not x_test_namespace.startswith("test-") or len(x_test_namespace) > 160:
            raise HTTPException(400, "Invalid isolated test namespace")
    return authenticate(token, x_test_namespace)
