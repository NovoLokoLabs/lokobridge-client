from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any, Mapping

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())
SOURCE_ROOT = ROOT / "src" / "python"
if not SOURCE_ROOT.is_dir():
    SOURCE_ROOT = ROOT / "src"
sys.path.insert(0, str(SOURCE_ROOT))

from lokobridge_client import (  # noqa: E402
    BridgeApiError,
    CancellationResponse,
    Capabilities,
    LokoBridgeClient,
    ProtocolError,
    StructuredError,
    parse_discovery,
    parse_job,
    validate_speech_request,
)

EXAMPLES = ROOT / "contracts" / "v1" / "examples"


def fixture(name: str) -> str:
    return (EXAMPLES / name).read_text(encoding="utf-8")


def fixture_json(name: str) -> dict[str, Any]:
    value = json.loads(fixture(name))
    assert isinstance(value, dict)
    return value


class ContractTests(unittest.TestCase):
    def test_protocol_major_rejection(self) -> None:
        value = fixture_json("discovery.json")
        value["protocolMajor"] = 2
        with self.assertRaises(ProtocolError):
            parse_discovery(json.dumps(value))

    def test_additive_minor_compatibility(self) -> None:
        value = fixture_json("discovery.json")
        value["protocolMinor"] = 9
        value["futureOptionalField"] = {"safe": True}
        parsed = parse_discovery(json.dumps(value))
        self.assertEqual(9, parsed.protocol_minor)

    def test_unknown_response_field_tolerance(self) -> None:
        job = parse_job(fixture_json("job-unknown-fields.json"))
        self.assertEqual("queued", job.state)

    def test_capability_negotiation(self) -> None:
        capabilities = Capabilities.from_mapping(fixture_json("capabilities.json"))
        self.assertTrue(capabilities.supports("speech.generate@1"))
        self.assertTrue(capabilities.supports("loudness.normalize@1"))
        self.assertFalse(capabilities.supports("future.capability@1"))
        self.assertEqual(11, len(capabilities.names))
        self.assertEqual("en", capabilities.languages[0]["code"])

    def test_error_parsing(self) -> None:
        error = StructuredError.from_mapping(fixture_json("error.json"))
        self.assertEqual("invalid_request", error.code)
        self.assertEqual("diag-001", error.diagnostic_id)
        self.assertFalse(error.retryable)

    def test_discovery_file_parsing(self) -> None:
        discovery = parse_discovery(fixture("discovery.json"))
        self.assertEqual("http://127.0.0.1:43117/lokobridge/v1/", discovery.base_url)
        self.assertEqual(24680, discovery.pid)

    def test_bearer_authentication(self) -> None:
        transport = FakeTransport()
        client = LokoBridgeClient(parse_discovery(fixture("discovery.json")), transport=transport)
        client.health()
        client.capabilities()
        self.assertNotIn("Authorization", transport.requests[0][2])
        self.assertEqual(
            "Bearer fixture-token-not-a-secret-000000000000000000000000",
            transport.requests[1][2]["Authorization"],
        )
        self.assertTrue(all("Origin" not in request[2] for request in transport.requests))

    def test_job_state_parsing(self) -> None:
        base = fixture_json("job-running.json")
        for state in ("queued", "loading", "running", "completed", "failed", "cancelled", "expired"):
            base["state"] = state
            self.assertEqual(state, parse_job(base).state)
        base["state"] = "mystery"
        with self.assertRaises(ProtocolError):
            parse_job(base)

    def test_cancellation_response(self) -> None:
        result = CancellationResponse.from_mapping(fixture_json("cancellation.json"))
        self.assertTrue(result.accepted)
        self.assertEqual("cancelled", result.state)

    def test_malformed_payload_rejection(self) -> None:
        with self.assertRaises(ProtocolError):
            validate_speech_request(fixture_json("malformed-speech-job-request.json"))

    def test_structured_error_from_client(self) -> None:
        transport = FakeTransport(error_status=400)
        client = LokoBridgeClient(parse_discovery(fixture("discovery.json")), transport=transport)
        with self.assertRaises(BridgeApiError) as raised:
            client.presets()
        self.assertEqual(400, raised.exception.status)
        self.assertEqual("invalid_request", raised.exception.error.code)

    def test_all_json_schemas_parse(self) -> None:
        schemas = list((ROOT / "contracts" / "v1" / "schemas").glob("*.json"))
        self.assertGreaterEqual(len(schemas), 10)
        for path in schemas:
            self.assertIsInstance(json.loads(path.read_text(encoding="utf-8")), dict, path.name)

    def test_openapi_contains_exact_endpoints_and_security_rules(self) -> None:
        text = (ROOT / "contracts" / "v1" / "lokobridge.openapi.yaml").read_text(encoding="utf-8")
        for path in (
            "/health:",
            "/capabilities:",
            "/profile/current:",
            "/presets:",
            "/assets/reference:",
            "/jobs/speech:",
            "/jobs/preset:",
            "/jobs/{id}:",
            "/jobs/{id}/audio:",
            "/events:",
        ):
            self.assertIn(f"  {path}", text)
        self.assertIn("http://127.0.0.1:{port}/lokobridge/v1", text)
        self.assertIn("MUST NOT enable\n    CORS", text)


class FakeTransport:
    def __init__(self, error_status: int | None = None) -> None:
        self.error_status = error_status
        self.requests: list[tuple[str, str, Mapping[str, str], bytes | None, float]] = []

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> tuple[int, Mapping[str, str], bytes]:
        self.requests.append((method, url, dict(headers), body, timeout))
        if self.error_status is not None:
            return self.error_status, {"Content-Type": "application/json"}, fixture("error.json").encode()
        filename = "health.json" if url.endswith("/health") else "capabilities.json"
        return 200, {"Content-Type": "application/json"}, fixture(filename).encode()


if __name__ == "__main__":
    unittest.main()
