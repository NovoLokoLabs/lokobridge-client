from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, ValidationError

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts" / "v1"


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    schemas = {path.name: load_json(path) for path in sorted((CONTRACT / "schemas").glob("*.json"))}
    for name, schema in schemas.items():
        Draft202012Validator.check_schema(schema)
        print(f"VALID schema {name}")

    examples = CONTRACT / "examples"
    fixture_map = {
        "discovery.json": "discovery.schema.json",
        "health.json": "health.schema.json",
        "capabilities.json": "capabilities.schema.json",
        "profile-current.json": "profile.schema.json",
        "presets.json": "presets.schema.json",
        "reference-asset.json": "reference-asset.schema.json",
        "speech-job-request.json": "speech-job-request.schema.json",
        "preset-job-request.json": "preset-job-request.schema.json",
        "job-running.json": "job.schema.json",
        "job-completed.json": "job.schema.json",
        "job-unknown-fields.json": "job.schema.json",
        "error.json": "error.schema.json",
        "cancellation.json": "cancellation.schema.json",
    }
    for fixture_name, schema_name in fixture_map.items():
        Draft202012Validator(schemas[schema_name]).validate(load_json(examples / fixture_name))
        print(f"VALID fixture {fixture_name}")

    malformed = load_json(examples / "malformed-speech-job-request.json")
    try:
        Draft202012Validator(schemas["speech-job-request.schema.json"]).validate(malformed)
    except ValidationError:
        print("VALID negative fixture malformed-speech-job-request.json")
    else:
        raise RuntimeError("Malformed speech fixture unexpectedly passed validation.")

    openapi = yaml.safe_load((CONTRACT / "lokobridge.openapi.yaml").read_text(encoding="utf-8"))
    if openapi.get("openapi") != "3.1.0" or openapi.get("info", {}).get("version") != "1.0.0":
        raise RuntimeError("OpenAPI document or client version is not 1.0.0.")
    if openapi.get("servers", [{}])[0].get("url") != "http://127.0.0.1:{port}/lokobridge/v1":
        raise RuntimeError("OpenAPI server is not the canonical loopback v1 URL.")
    expected = {
        "/health": {"get"},
        "/capabilities": {"get"},
        "/profile/current": {"get"},
        "/presets": {"get"},
        "/assets/reference": {"post"},
        "/jobs/speech": {"post"},
        "/jobs/preset": {"post"},
        "/jobs/{id}": {"get", "delete", "parameters"},
        "/jobs/{id}/audio": {"get", "parameters"},
        "/events": {"get"},
    }
    actual = {path: set(value) for path, value in openapi.get("paths", {}).items()}
    if actual != expected:
        raise RuntimeError(f"OpenAPI endpoint set changed: {actual!r}")
    if openapi["paths"]["/health"]["get"].get("security") != []:
        raise RuntimeError("Health must be the sole unauthenticated endpoint.")
    for path, operations in openapi["paths"].items():
        if path == "/health":
            continue
        for method, operation in operations.items():
            if method != "parameters" and operation.get("security") == []:
                raise RuntimeError(f"Unexpected unauthenticated endpoint: {method.upper()} {path}")
    print("VALID OpenAPI 3.1 protocol surface and security inheritance")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
