from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from .models import (
    BASE_PATH,
    MAXIMUM_REFERENCE_UPLOAD_BYTES,
    SUPPORTED_AUDIO_MIME_TYPES,
    BridgeApiError,
    CancellationResponse,
    Capabilities,
    DiscoveryDocument,
    ProtocolError,
    StructuredError,
    parse_job,
    validate_speech_request,
)

Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, Mapping[str, str], bytes]]


class LokoBridgeClient:
    def __init__(
        self,
        discovery: DiscoveryDocument,
        transport: Transport | None = None,
        metadata_timeout: float = 5.0,
    ) -> None:
        if not discovery.base_url.startswith("http://127.0.0.1:") or not discovery.base_url.endswith(BASE_PATH):
            raise ProtocolError("LokoBridge must use the canonical 127.0.0.1 v1 base URL.")
        self._base_url = discovery.base_url
        self._token = discovery.bearer_token
        self._transport = transport or _urllib_transport
        self._metadata_timeout = metadata_timeout

    def health(self) -> Mapping[str, Any]:
        return self._json("GET", "health", authenticate=False, timeout=2.0)

    def capabilities(self) -> Capabilities:
        return Capabilities.from_mapping(self._json("GET", "capabilities"))

    def current_profile(self) -> Mapping[str, Any]:
        return self._json("GET", "profile/current")

    def presets(self) -> Mapping[str, Any]:
        return self._json("GET", "presets")

    def upload_reference(
        self,
        audio: bytes,
        mime_type: str,
        client_name: str,
        client_version: str,
        request_id: str,
        timeout: float = 60.0,
    ) -> Mapping[str, Any]:
        if mime_type not in SUPPORTED_AUDIO_MIME_TYPES:
            raise ProtocolError(f"Unsupported audio MIME type '{mime_type}'.")
        if len(audio) > MAXIMUM_REFERENCE_UPLOAD_BYTES:
            raise ProtocolError(f"Reference audio exceeds {MAXIMUM_REFERENCE_UPLOAD_BYTES} bytes.")
        if not all(item.strip() for item in (client_name, client_version, request_id)):
            raise ProtocolError("clientName, clientVersion, and requestId are required.")
        headers = {
            "Content-Type": mime_type,
            "X-LokoBridge-Client-Name": client_name,
            "X-LokoBridge-Client-Version": client_version,
            "X-LokoBridge-Request-Id": request_id,
        }
        return self._json("POST", "assets/reference", audio, headers, timeout=timeout)

    def create_speech_job(self, request: Mapping[str, Any]):
        validate_speech_request(request)
        return parse_job(self._json("POST", "jobs/speech", _encode_json(request), {"Content-Type": "application/json"}, 10.0))

    def create_preset_job(self, request: Mapping[str, Any]):
        _validate_preset_request(request)
        return parse_job(self._json("POST", "jobs/preset", _encode_json(request), {"Content-Type": "application/json"}, 10.0))

    def get_job(self, job_id: str):
        return parse_job(self._json("GET", f"jobs/{_safe_id(job_id)}"))

    def get_job_audio(self, job_id: str, timeout: float = 60.0) -> bytes:
        _, _, body = self._request("GET", f"jobs/{_safe_id(job_id)}/audio", timeout=timeout)
        return body

    def cancel_job(self, job_id: str) -> CancellationResponse:
        return CancellationResponse.from_mapping(self._json("DELETE", f"jobs/{_safe_id(job_id)}", timeout=10.0))

    def _json(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        authenticate: bool = True,
    ) -> Mapping[str, Any]:
        _, _, payload = self._request(method, path, body, headers, timeout, authenticate)
        try:
            value = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ProtocolError(f"LokoBridge returned invalid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise ProtocolError("LokoBridge JSON response must be an object.")
        return value

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        authenticate: bool = True,
    ) -> tuple[int, Mapping[str, str], bytes]:
        request_headers = dict(headers or {})
        if any(key.lower() == "origin" for key in request_headers):
            raise ProtocolError("Browser Origin headers are prohibited by LokoBridge.")
        if authenticate:
            request_headers["Authorization"] = f"Bearer {self._token}"
        status, response_headers, payload = self._transport(
            method, self._base_url + path, request_headers, body, timeout or self._metadata_timeout
        )
        if 200 <= status < 300:
            return status, response_headers, payload
        try:
            error_value = json.loads(payload)
            error = StructuredError.from_mapping(error_value)
        except (json.JSONDecodeError, UnicodeDecodeError, ProtocolError, TypeError):
            error = StructuredError(
                "invalid_error_response",
                f"LokoBridge returned HTTP {status} without a valid structured error.",
                False,
                "unavailable",
                "unavailable",
            )
        raise BridgeApiError(status, error)


def _urllib_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> tuple[int, Mapping[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _encode_json(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _safe_id(value: str) -> str:
    from urllib.parse import quote

    if not value.strip():
        raise ProtocolError("Job id is required.")
    return quote(value, safe="")


def _validate_preset_request(value: Mapping[str, Any]) -> None:
    required = ("clientName", "clientVersion", "requestId", "referenceAssetId", "displayName")
    if not all(isinstance(value.get(key), str) and value[key].strip() for key in required):
        raise ProtocolError("Preset request is missing a required string field.")
