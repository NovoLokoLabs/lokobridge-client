from __future__ import annotations

import json
import io
import sys
import threading
import unittest
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())
sys.path.insert(0, str(ROOT / "src" / "python"))

import lokobridge_client.client as client_module  # noqa: E402
from lokobridge_client import BridgeApiError, DiscoveryDocument, LokoBridgeClient, ProtocolError  # noqa: E402

EXAMPLES = ROOT / "contracts" / "v1" / "examples"
TOKEN = "test-bearer-token-00000000000000000000000000000000"
INSTANCE_ID = "b597815c-fd0a-4f2d-ac6e-7ac2e495bc02"
WAV = b"RIFF" + (4).to_bytes(4, "little") + b"WAVE"


def fixture_bytes(name: str) -> bytes:
    return (EXAMPLES / name).read_bytes()


@dataclass
class Response:
    status: int = 200
    headers: Mapping[str, str] | None = None
    body: bytes = b""


class ServerState:
    def __init__(self, responder: Callable[[str, str, Mapping[str, str], bytes], Response]) -> None:
        self.responder = responder
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []


@contextmanager
def running_server(
    responder: Callable[[str, str, Mapping[str, str], bytes], Response],
) -> Iterator[tuple[ThreadingHTTPServer, ServerState]]:
    state = ServerState(responder)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def do_GET(self) -> None:  # noqa: N802
            self._respond()

        def do_POST(self) -> None:  # noqa: N802
            self._respond()

        def do_DELETE(self) -> None:  # noqa: N802
            self._respond()

        def _respond(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b""
            headers = {key: value for key, value in self.headers.items()}
            state.requests.append((self.command, self.path, headers, body))
            response = state.responder(self.command, self.path, headers, body)
            self.send_response(response.status)
            for key, value in (response.headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(response.body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def discovery(port: int) -> DiscoveryDocument:
    return DiscoveryDocument(
        protocol_major=1,
        protocol_minor=0,
        capabilities_revision=1,
        port=port,
        pid=1234,
        instance_id=INSTANCE_ID,
        bearer_token=TOKEN,
        started_at_utc="2026-07-23T00:00:00Z",
    )


def json_response(name: str, status: int = 200) -> Response:
    body = fixture_bytes(name)
    return Response(status, {"Content-Type": "application/json", "Content-Length": str(len(body))}, body)


class DefaultHttpTransportTests(unittest.TestCase):
    def test_redirects_are_never_followed_or_forward_authentication(self) -> None:
        collector_response = Response(200, {"Content-Type": "application/json"}, fixture_bytes("capabilities.json"))
        with running_server(lambda *_: collector_response) as (collector, collector_state):
            redirect_status = 301
            destination = f"http://127.0.0.1:{collector.server_port}/stolen?token={TOKEN}"

            def redirector(*_: Any) -> Response:
                return Response(redirect_status, {"Location": destination}, b"raw redirect response")

            with running_server(redirector) as (bridge, bridge_state):
                client = LokoBridgeClient(discovery(bridge.server_port))
                for status in (301, 302, 303, 307, 308):
                    redirect_status = status
                    with self.assertRaisesRegex(ProtocolError, "redirects are prohibited") as raised:
                        client.capabilities()
                    rendered = str(raised.exception)
                    self.assertNotIn(TOKEN, rendered)
                    self.assertNotIn(destination, rendered)
                    self.assertNotIn(INSTANCE_ID, rendered)
                    self.assertNotIn("raw redirect response", rendered)

            self.assertEqual(5, len(bridge_state.requests))
            self.assertTrue(
                all(request[2].get("Authorization") == f"Bearer {TOKEN}" for request in bridge_state.requests)
            )
            self.assertEqual([], collector_state.requests)

    def test_transport_rejects_every_noncanonical_url_before_network_access(self) -> None:
        with running_server(lambda *_: json_response("health.json")) as (server, state):
            transport = client_module._DefaultUrllibTransport(server.server_port)
            bad_urls = (
                f"https://127.0.0.1:{server.server_port}/lokobridge/v1/health",
                f"http://localhost:{server.server_port}/lokobridge/v1/health",
                f"http://127.0.0.1:{server.server_port + 1}/lokobridge/v1/health",
                f"http://user:pass@127.0.0.1:{server.server_port}/lokobridge/v1/health",
                f"http://127.0.0.1:{server.server_port}/outside",
                f"http://127.0.0.1:{server.server_port}/lokobridge/v1/health?query=yes",
                f"http://127.0.0.1:{server.server_port}/lokobridge/v1/health#fragment",
                f"http://127.0.0.1:{server.server_port}/lokobridge/v1/../health",
                f"http://127.0.0.1:{server.server_port}/lokobridge/v1/%2e%2e/health",
            )
            for url in bad_urls:
                with self.assertRaises(ProtocolError, msg=url):
                    transport("GET", url, {"Authorization": f"Bearer {TOKEN}"}, None, 1.0)
            self.assertEqual([], state.requests)

    def test_content_length_rejects_oversized_json_before_body_read(self) -> None:
        response = Response(200, {"Content-Type": "application/json", "Content-Length": "9"}, b"{}")
        with running_server(lambda *_: response) as (server, _):
            with mock.patch.object(client_module, "_MAX_JSON_RESPONSE_BYTES", 8):
                with self.assertRaisesRegex(ProtocolError, "exceeds the permitted size"):
                    LokoBridgeClient(discovery(server.server_port)).health()

    def test_streamed_json_without_content_length_is_bounded(self) -> None:
        response = Response(200, {"Content-Type": "application/json"}, b"x" * 9)
        with running_server(lambda *_: response) as (server, _):
            with mock.patch.object(client_module, "_MAX_JSON_RESPONSE_BYTES", 8):
                with self.assertRaisesRegex(ProtocolError, "exceeds the permitted size"):
                    LokoBridgeClient(discovery(server.server_port)).health()

    def test_false_content_length_is_treated_as_streamed_and_bounded(self) -> None:
        with self.assertRaisesRegex(ProtocolError, "exceeds the permitted size"):
            client_module._read_bounded(io.BytesIO(b"x" * 9), {"Content-Length": False}, 8)

    def test_oversized_structured_error_is_bounded_and_not_exposed(self) -> None:
        raw_body = b'{"code":"invalid_request","message":"TOP SECRET RAW BODY"}'
        response = Response(400, {"Content-Type": "application/json"}, raw_body)
        with running_server(lambda *_: response) as (server, _):
            with mock.patch.object(client_module, "_MAX_JSON_RESPONSE_BYTES", 8):
                with self.assertRaises(ProtocolError) as raised:
                    LokoBridgeClient(discovery(server.server_port)).presets()
        rendered = str(raised.exception)
        self.assertNotIn("TOP SECRET", rendered)
        self.assertNotIn(TOKEN, rendered)
        self.assertNotIn(INSTANCE_ID, rendered)

    def test_structured_error_does_not_expose_untrusted_or_discovery_values(self) -> None:
        discovery_path = "C:" + r"\Users\person\AppData\Local\OmniLoko\Bridge\endpoint-v1.json"
        value = {
            "code": "invalid_request",
            "message": f"raw response {TOKEN} {discovery_path}",
            "retryable": False,
            "diagnosticId": INSTANCE_ID,
            "requestId": f"http://redirect.invalid/{TOKEN}",
        }
        body = json.dumps(value).encode()
        response = Response(400, {"Content-Type": "application/json"}, body)
        with running_server(lambda *_: response) as (server, _):
            with self.assertRaises(BridgeApiError) as raised:
                LokoBridgeClient(discovery(server.server_port)).presets()
        error = raised.exception
        self.assertEqual("invalid_request", error.error.code)
        self.assertEqual("unavailable", error.error.diagnostic_id)
        self.assertEqual("unavailable", error.error.request_id)
        rendered = str(error)
        for sensitive in (TOKEN, INSTANCE_ID, discovery_path, "redirect.invalid", "raw response"):
            self.assertNotIn(sensitive, rendered)

    def test_oversized_audio_is_rejected_from_declared_length(self) -> None:
        response = Response(200, {"Content-Type": "audio/wav", "Content-Length": "13"}, WAV)
        with running_server(lambda *_: response) as (server, _):
            with mock.patch.object(client_module, "_MAX_AUDIO_RESPONSE_BYTES", 12):
                with self.assertRaisesRegex(ProtocolError, "exceeds the permitted size"):
                    LokoBridgeClient(discovery(server.server_port)).get_job_audio("job-001")

    def test_audio_requires_wav_content_type_and_valid_body(self) -> None:
        content_type: str | None = "text/plain"
        audio_body = WAV

        def audio_response(*_: Any) -> Response:
            headers = {} if content_type is None else {"Content-Type": content_type}
            return Response(200, headers, audio_body)

        with running_server(audio_response) as (server, _):
            client = LokoBridgeClient(discovery(server.server_port))
            for invalid in ("text/plain", "application/json", None):
                content_type = invalid
                with self.assertRaisesRegex(ProtocolError, "Content-Type audio/wav"):
                    client.get_job_audio("job-001")
            content_type = "audio/wav; charset=binary"
            self.assertEqual(WAV, client.get_job_audio("job-001"))
            content_type = "audio/wav"
            audio_body = b"not a wave file"
            with self.assertRaisesRegex(ProtocolError, "invalid WAV"):
                client.get_job_audio("job-001")

    def test_ordinary_endpoints_use_default_transport(self) -> None:
        def responder(method: str, path: str, _headers: Mapping[str, str], _body: bytes) -> Response:
            routes = {
                ("GET", "/lokobridge/v1/health"): "health.json",
                ("GET", "/lokobridge/v1/capabilities"): "capabilities.json",
                ("GET", "/lokobridge/v1/presets"): "presets.json",
                ("POST", "/lokobridge/v1/jobs/speech"): "job-running.json",
                ("GET", "/lokobridge/v1/jobs/job-001"): "job-running.json",
                ("DELETE", "/lokobridge/v1/jobs/job-001"): "cancellation.json",
            }
            if path == "/lokobridge/v1/jobs/job-001/audio":
                return Response(200, {"Content-Type": "audio/wav"}, WAV)
            return json_response(routes[(method, path)])

        with running_server(responder) as (server, state):
            global_opener = client_module.urllib.request._opener
            client = LokoBridgeClient(discovery(server.server_port))
            self.assertEqual("ok", client.health()["status"])
            self.assertTrue(client.capabilities().supports("speech.generate@1"))
            self.assertEqual(1, len(client.presets()["presets"]))
            request = json.loads(fixture_bytes("speech-job-request.json"))
            self.assertEqual("job-001", client.create_speech_job(request).id)
            self.assertEqual("running", client.get_job("job-001").state)
            self.assertTrue(client.cancel_job("job-001").accepted)
            self.assertEqual(WAV, client.get_job_audio("job-001"))
            self.assertIs(global_opener, client_module.urllib.request._opener)

        self.assertNotIn("Authorization", state.requests[0][2])
        self.assertTrue(all("Origin" not in request[2] for request in state.requests))
        self.assertTrue(all(request[2].get("Authorization") == f"Bearer {TOKEN}" for request in state.requests[1:]))

    def test_injected_transport_signature_and_behavior_remain_compatible(self) -> None:
        calls: list[tuple[str, str, Mapping[str, str], bytes | None, float]] = []

        def custom(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            calls.append((method, url, headers, body, timeout))
            return 200, {"Content-Type": "application/json"}, fixture_bytes("health.json")

        client = LokoBridgeClient(discovery(43117), transport=custom)
        self.assertEqual("ok", client.health()["status"])
        self.assertEqual(1, len(calls))
        self.assertEqual("http://127.0.0.1:43117/lokobridge/v1/health", calls[0][1])


if __name__ == "__main__":
    unittest.main()
