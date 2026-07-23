"""Dependency-free client contracts for LokoBridge protocol v1."""

__version__ = "1.0.0"
__protocol_version__ = "1.0"

from .client import LokoBridgeClient
from .models import (
    BridgeApiError,
    CancellationResponse,
    Capabilities,
    DiscoveryDocument,
    Job,
    ProtocolError,
    StructuredError,
    parse_discovery,
    parse_job,
    validate_speech_request,
)

__all__ = [
    "BridgeApiError",
    "CancellationResponse",
    "Capabilities",
    "DiscoveryDocument",
    "Job",
    "LokoBridgeClient",
    "ProtocolError",
    "StructuredError",
    "parse_discovery",
    "parse_job",
    "validate_speech_request",
    "__protocol_version__",
    "__version__",
]
