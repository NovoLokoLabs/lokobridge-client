from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
BASE_PATH = "/lokobridge/v1/"
MAXIMUM_TEXT_LENGTH = 20_000
MAXIMUM_REFERENCE_UPLOAD_BYTES = 52_428_800
SUPPORTED_AUDIO_MIME_TYPES = frozenset(
    {"audio/wav", "audio/x-wav", "audio/flac", "audio/mpeg", "audio/ogg", "audio/webm"}
)
JOB_STATES = frozenset({"queued", "loading", "running", "completed", "failed", "cancelled", "expired"})


class ProtocolError(ValueError):
    """A local document or response violates the LokoBridge contract."""


@dataclass(frozen=True)
class StructuredError:
    code: str
    message: str
    retryable: bool
    diagnostic_id: str
    request_id: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "StructuredError":
        try:
            return cls(
                code=_required_string(value, "code"),
                message=_required_string(value, "message"),
                retryable=_required_bool(value, "retryable"),
                diagnostic_id=_required_string(value, "diagnosticId"),
                request_id=_required_string(value, "requestId"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ProtocolError(f"Invalid structured error: {exc}") from exc


class BridgeApiError(RuntimeError):
    def __init__(self, status: int, error: StructuredError) -> None:
        super().__init__(error.message)
        self.status = status
        self.error = error


@dataclass(frozen=True)
class DiscoveryDocument:
    protocol_major: int
    protocol_minor: int
    capabilities_revision: int
    port: int
    pid: int
    instance_id: str
    bearer_token: str
    started_at_utc: str

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}{BASE_PATH}"


@dataclass(frozen=True)
class Capabilities:
    protocol_major: int
    protocol_minor: int
    capabilities_revision: int
    names: frozenset[str]
    languages: tuple[Mapping[str, Any], ...]
    limits: Mapping[str, Any]

    def supports(self, capability: str) -> bool:
        return capability in self.names

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any], supported_major: int = PROTOCOL_MAJOR) -> "Capabilities":
        major = _required_int(value, "protocolMajor")
        if major != supported_major:
            raise ProtocolError(f"Unsupported protocol major {major}; expected {supported_major}.")
        names = value.get("capabilities")
        languages = value.get("languages")
        limits = value.get("limits")
        if not isinstance(names, list) or not all(isinstance(item, str) for item in names):
            raise ProtocolError("capabilities must be an array of strings.")
        if not isinstance(limits, dict):
            raise ProtocolError("limits must be an object.")
        if not isinstance(languages, list) or not all(isinstance(item, dict) for item in languages):
            raise ProtocolError("languages must be an array of objects.")
        return cls(
            protocol_major=major,
            protocol_minor=_required_int(value, "protocolMinor"),
            capabilities_revision=_required_int(value, "capabilitiesRevision"),
            names=frozenset(names),
            languages=tuple(languages),
            limits=limits,
        )


@dataclass(frozen=True)
class Job:
    id: str
    request_id: str
    kind: str
    state: str
    created_at_utc: str
    updated_at_utc: str
    progress: float | None = None
    audio_available: bool = False
    preset_id: str | None = None
    error: StructuredError | None = None


@dataclass(frozen=True)
class CancellationResponse:
    job_id: str
    accepted: bool
    state: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CancellationResponse":
        state = _required_string(value, "state")
        _validate_job_state(state)
        return cls(
            job_id=_required_string(value, "jobId"),
            accepted=_required_bool(value, "accepted"),
            state=state,
        )


def discovery_path(local_app_data: str | os.PathLike[str] | None = None) -> Path:
    configured = os.fspath(local_app_data) if local_app_data is not None else os.environ.get("LOCALAPPDATA")
    if not configured:
        raise ProtocolError("LOCALAPPDATA is not available.")
    root = Path(configured)
    return root / "OmniLoko" / "Bridge" / "endpoint-v1.json"


def parse_discovery(text: str, supported_major: int = PROTOCOL_MAJOR) -> DiscoveryDocument:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"Discovery document is invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ProtocolError("Discovery document must be an object.")

    major = _required_int(value, "protocolMajor")
    minor = _required_int(value, "protocolMinor")
    revision = _required_int(value, "capabilitiesRevision")
    port = _required_int(value, "port")
    pid = _required_int(value, "pid")
    instance = _required_string(value, "instanceId")
    token = _required_string(value, "bearerToken")
    started = _required_string(value, "startedAtUtc")
    if major != supported_major:
        raise ProtocolError(f"Unsupported protocol major {major}; expected {supported_major}.")
    if minor < 0 or revision < 1 or not 1 <= port <= 65535 or pid < 1:
        raise ProtocolError("Discovery version, process, or port is invalid.")
    try:
        uuid.UUID(instance)
        datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProtocolError("Discovery identity or start time is invalid.") from exc
    if len(token) < 32:
        raise ProtocolError("Discovery bearer token is too short.")
    return DiscoveryDocument(major, minor, revision, port, pid, instance, token, started)


def parse_job(value: Mapping[str, Any]) -> Job:
    state = _required_string(value, "state")
    _validate_job_state(state)
    error_value = value.get("error")
    error = StructuredError.from_mapping(error_value) if isinstance(error_value, dict) else None
    progress = value.get("progress")
    if progress is not None and not isinstance(progress, (int, float)):
        raise ProtocolError("Job progress must be numeric or null.")
    return Job(
        id=_required_string(value, "id"),
        request_id=_required_string(value, "requestId"),
        kind=_required_string(value, "kind"),
        state=state,
        created_at_utc=_required_string(value, "createdAtUtc"),
        updated_at_utc=_required_string(value, "updatedAtUtc"),
        progress=float(progress) if progress is not None else None,
        audio_available=bool(value.get("audioAvailable", False)),
        preset_id=value.get("presetId") if isinstance(value.get("presetId"), str) else None,
        error=error,
    )


def validate_speech_request(value: Mapping[str, Any]) -> None:
    allowed = {"clientName", "clientVersion", "requestId", "text", "language", "normalizeLoudness", "voice"}
    if set(value) - allowed:
        raise ProtocolError("Speech request contains unknown fields.")
    for key in ("clientName", "clientVersion", "requestId", "text"):
        _required_string(value, key)
    text = value["text"]
    if not 1 <= len(text) <= MAXIMUM_TEXT_LENGTH:
        raise ProtocolError(f"text must contain 1 to {MAXIMUM_TEXT_LENGTH} Unicode scalar values.")
    voice = value.get("voice")
    if not isinstance(voice, dict):
        raise ProtocolError("voice is required and must be an object.")
    kind = _required_string(voice, "kind")
    if kind == "preset" and isinstance(voice.get("presetId"), str) and voice["presetId"]:
        return
    if kind == "reference" and isinstance(voice.get("referenceAssetId"), str) and voice["referenceAssetId"]:
        return
    if kind == "profile-current":
        return
    raise ProtocolError("Voice selection is invalid.")


def _validate_job_state(state: str) -> None:
    if state not in JOB_STATES:
        raise ProtocolError(f"Unknown job state '{state}'.")


def _required_string(value: Mapping[str, Any], key: str) -> str:
    result = value[key]
    if not isinstance(result, str) or not result.strip():
        raise TypeError(f"{key} must be a non-empty string")
    return result


def _required_int(value: Mapping[str, Any], key: str) -> int:
    result = value[key]
    if not isinstance(result, int) or isinstance(result, bool):
        raise TypeError(f"{key} must be an integer")
    return result


def _required_bool(value: Mapping[str, Any], key: str) -> bool:
    result = value[key]
    if not isinstance(result, bool):
        raise TypeError(f"{key} must be a boolean")
    return result
