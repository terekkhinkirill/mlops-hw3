"""Start the separate native inference profile; keep this terminal running."""
import os
import shutil
from pathlib import Path

root = Path(__file__).resolve().parents[1]
for line in (root / "profiles/ollama-native.env").read_text().splitlines():
    if line and not line.startswith("#"):
        key, value = line.split("=", 1)
        os.environ[key] = value
binary = shutil.which("ollama") or "/opt/homebrew/bin/ollama"
os.execv(binary, [binary, "serve"])
