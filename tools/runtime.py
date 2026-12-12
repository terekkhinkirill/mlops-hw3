"""Local CLI helpers. Values from .env are parsed as data, never executed."""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_env():
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def docker(*args):
    binary = shutil.which("docker")
    fallback = Path("/Applications/Docker.app/Contents/Resources/bin/docker")
    if not binary and fallback.exists():
        binary = str(fallback)
    if not binary:
        raise SystemExit("Install and start Docker Desktop first")
    return subprocess.run([binary, "compose", *args], cwd=ROOT, check=True)


def base_url():
    return "http://127.0.0.1:" + os.getenv("APP_PORT", "8083")


def headers(user="alice", namespace=None, config=None):
    token = os.environ.get(user.upper() + "_TOKEN")
    if not token:
        raise SystemExit("Missing user token; run make bootstrap")
    result = {"Authorization": "Bearer " + token}
    if namespace:
        result |= {"X-Test-Namespace": namespace, "X-Admin-Token": os.environ["ADMIN_TOKEN"]}
    if config:
        result |= {"X-Agent-Config": config, "X-Admin-Token": os.environ["ADMIN_TOKEN"]}
    return result
