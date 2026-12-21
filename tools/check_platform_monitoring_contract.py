"""Verify the SDK's generated forward-session contract against its Platform source receipt."""
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
contract = ROOT / "contracts/platform-monitoring.openapi.json"
receipt = json.loads((ROOT / "contracts/platform-monitoring.source.json").read_text())
raw = contract.read_bytes()
assert receipt["repository"] == "EPOCHDevs/EpochPlatform"
assert receipt["path"] == "contracts/monitoring.openapi.json"
assert re.fullmatch(r"[a-f0-9]{40}", receipt["revision"])
assert receipt["sha256"] == hashlib.sha256(raw).hexdigest()
assert json.loads(raw)["x-epoch-contract-owner"] == "EpochPlatform"
for path in ("python/epoch-sdk/src/epoch_sdk/data/platform-monitoring.openapi.json",
             "typescript/epoch-sdk/platform-monitoring.openapi.json"):
    assert (ROOT / path).read_bytes() == raw, path
for path, digest in receipt["generated"].items():
    assert hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == digest, path
