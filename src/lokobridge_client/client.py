from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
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

_MAX_JSON_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_AUDIO_RESPONSE_BYTES = 256 * 1024 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SAFE_ERROR_IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")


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
        self._instance_id = discovery.instance_id
        self._transport = transport or _DefaultUrllibTransport(discovery.port)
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
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ProtocolError("LokoBridge returned invalid JSON.") from None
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
        else:
            safe_code = _safe_error_identifier(error.code, self._token, self._instance_id)
            if safe_code == "unavailable":
                safe_code = "invalid_error_response"
            error = StructuredError(
                safe_code,
                f"LokoBridge request failed with error code '{safe_code}'.",
                error.retryable,
                _safe_error_identifier(error.diagnostic_id, self._token, self._instance_id),
                _safe_error_identifier(error.request_id, self._token, self._instance_id),
            )
        raise BridgeApiError(status, error)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):  # noqa: ANN001
        return None


class _DefaultUrllibTransport:
    def __init__(self, expected_port: int) -> None:
        self._expected_port = expected_port
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, Mapping[str, str], bytes]:
        parsed = _validate_request_url(url, self._expected_port)
        request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        try:
            response = self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            try:
                if exc.code in _REDIRECT_STATUSES:
                    raise ProtocolError("LokoBridge redirects are prohibited.")
                response_headers = dict(exc.headers.items()) if exc.headers is not None else {}
                payload = _read_bounded(exc, response_headers, _MAX_JSON_RESPONSE_BYTES)
                return exc.code, response_headers, payload
            finally:
                exc.close()
        except (urllib.error.URLError, OSError, ValueError):
            raise ProtocolError("LokoBridge request failed.") from None

        with response:
            status = response.status
            if status in _REDIRECT_STATUSES:
                raise ProtocolError("LokoBridge redirects are prohibited.")
            response_headers = dict(response.headers.items())
            is_audio = _is_audio_path(parsed.path)
            if is_audio:
                _validate_audio_content_type(response.headers)
            payload = _read_bounded(
                response,
                response.headers,
                _MAX_AUDIO_RESPONSE_BYTES if is_audio else _MAX_JSON_RESPONSE_BYTES,
            )
            if is_audio:
                _validate_wav(payload)
            return status, response_headers, payload


def _validate_request_url(url: str, expected_port: int) -> urllib.parse.SplitResult:
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ProtocolError("LokoBridge request URL is invalid.") from None
    expected_netloc = f"127.0.0.1:{expected_port}"
    decoded_path = urllib.parse.unquote(parsed.path)
    path_segments = decoded_path.split("/")
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or port != expected_port
        or parsed.netloc != expected_netloc
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.query)
        or bool(parsed.fragment)
        or not parsed.path.startswith(BASE_PATH)
        or parsed.path == BASE_PATH
        or "\\" in decoded_path
        or "" in path_segments[4:]
        or any(segment in {".", ".."} for segment in path_segments)
    ):
        raise ProtocolError("LokoBridge request URL is outside the canonical loopback v1 endpoint.")
    return parsed


def _read_bounded(stream, headers: Mapping[str, str], limit: int) -> bytes:  # noqa: ANN001
    content_length = _header_value(headers, "Content-Length")
    if content_length not in (None, "", False):
        try:
            declared_length = int(content_length, 10)
        except (TypeError, ValueError):
            raise ProtocolError("LokoBridge returned an invalid Content-Length.") from None
        if declared_length < 0:
            raise ProtocolError("LokoBridge returned an invalid Content-Length.")
        if declared_length > limit:
            raise ProtocolError("LokoBridge response exceeds the permitted size.")
    payload = bytearray()
    while len(payload) <= limit:
        chunk = stream.read(min(64 * 1024, limit + 1 - len(payload)))
        if not chunk:
            break
        payload.extend(chunk)
    if len(payload) > limit:
        raise ProtocolError("LokoBridge response exceeds the permitted size.")
    return bytes(payload)


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


def _is_audio_path(path: str) -> bool:
    relative = path.removeprefix(BASE_PATH)
    parts = relative.split("/")
    return len(parts) == 3 and parts[0] == "jobs" and bool(parts[1]) and parts[2] == "audio"


def _validate_audio_content_type(headers: Mapping[str, str]) -> None:
    value = _header_value(headers, "Content-Type")
    media_type = value.split(";", 1)[0].strip().lower() if value else ""
    if media_type != "audio/wav":
        raise ProtocolError("LokoBridge audio response must use Content-Type audio/wav.")


def _validate_wav(payload: bytes) -> None:
    if len(payload) < 12 or payload[:4] != b"RIFF" or payload[8:12] != b"WAVE":
        raise ProtocolError("LokoBridge returned invalid WAV audio.")


def _redact_sensitive(value: str, *sensitive_values: str) -> str:
    result = value
    for sensitive in sensitive_values:
        if sensitive:
            result = result.replace(sensitive, "[redacted]")
    return result


def _safe_error_identifier(value: str, *sensitive_values: str) -> str:
    result = _redact_sensitive(value, *sensitive_values)
    return result if _SAFE_ERROR_IDENTIFIER.fullmatch(result) else "unavailable"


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
