from __future__ import annotations

import argparse
import hashlib
import re
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

VERSION = "1.0.0"
FORBIDDEN_SUFFIXES = {
    ".pt", ".pth", ".onnx", ".safetensors", ".gguf", ".wav", ".mp3", ".flac", ".ogg", ".webm", ".mp4"
}
FORBIDDEN_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "bin", "obj", ".git"}
FORBIDDEN_BASENAMES = {
    ".env",
    "endpoint-v1.json",
    "omnivoice_worker.py",
}
FORBIDDEN_BYTES = (
    b"C:" + b"\\Users\\",
    b"C:" + b"/" + b"Users/",
    b"M:" + b"\\",
    b"/" + b"home/",
    b"/" + b"Users/",
    b"github_" + b"pat_",
    b"gh" + b"p_",
    b"LOKOBRIDGE_" + b"DEPLOY_KEY",
    b"PYPI_" + b"API_TOKEN",
    b"AK" + b"IA",
    b"BEGIN " + b"PRIVATE KEY",
)
PYTHON_FORBIDDEN_BYTES = (
    b"github.com/NovoLokoLabs/" + b"LokoBridge",
)
PYTHON_RUNTIME_FILES = {
    "lokobridge_client/__init__.py",
    "lokobridge_client/client.py",
    "lokobridge_client/models.py",
    "lokobridge_client/protocol-metadata.json",
    "lokobridge_client/py.typed",
}
PYTHON_DIST_INFO_FILES = {
    f"lokobridge_client-{VERSION}.dist-info/licenses/LICENSE",
    f"lokobridge_client-{VERSION}.dist-info/METADATA",
    f"lokobridge_client-{VERSION}.dist-info/WHEEL",
    f"lokobridge_client-{VERSION}.dist-info/top_level.txt",
    f"lokobridge_client-{VERSION}.dist-info/RECORD",
}
PUBLIC_LICENSE_MARKERS = (
    b"download, install,\nexecute, and use unmodified copies",
    b"create derivative works",
    b"redistribute, sublicense, sell",
    b"grants no rights in any model, voice, media, application, host",
    b'PROVIDED "AS IS", WITHOUT WARRANTY',
    b"Source visibility does not make this package open source",
)
SDIST_ROOT_FILES = {
    "CHANGELOG.md",
    "LICENSE",
    "MANIFEST.in",
    "PKG-INFO",
    "README.md",
    "SOURCE_PROVENANCE.json",
    "pyproject.toml",
    "setup.cfg",
}
SDIST_EGG_INFO_FILES = {
    "PKG-INFO",
    "SOURCES.txt",
    "dependency_links.txt",
    "top_level.txt",
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_member(name: str, data: bytes, extra_forbidden_bytes: tuple[bytes, ...] = ()) -> None:
    path = PurePosixPath(name.replace("\\", "/"))
    lowered = {part.lower() for part in path.parts}
    if (
        lowered & FORBIDDEN_PARTS
        or path.name.lower() in FORBIDDEN_BASENAMES
        or path.suffix.lower() in FORBIDDEN_SUFFIXES
    ):
        raise RuntimeError(f"Forbidden package entry: {name}")
    for marker in FORBIDDEN_BYTES + extra_forbidden_bytes:
        if marker in data:
            raise RuntimeError(f"Forbidden personal path or secret marker in {name}: {marker!r}")


def zip_entries(path: Path, extra_forbidden_bytes: tuple[bytes, ...] = ()) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        result = {name: archive.read(name) for name in archive.namelist() if not name.endswith("/")}
    for name, data in result.items():
        verify_member(name, data, extra_forbidden_bytes)
    return result


def tar_entries(path: Path, extra_forbidden_bytes: tuple[bytes, ...] = ()) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive.getmembers():
            if member.isfile():
                stream = archive.extractfile(member)
                if stream is not None:
                    result[member.name] = stream.read()
    for name, data in result.items():
        verify_member(name, data, extra_forbidden_bytes)
    return result


def nuspec(entries: dict[str, bytes], package_id: str) -> ET.Element:
    name = f"{package_id}.nuspec"
    if name not in entries:
        raise RuntimeError(f"Missing {name}")
    return ET.fromstring(entries[name])


def verify_nuget(directory: Path) -> list[Path]:
    expected = [
        directory / f"LokoBridge.Contracts.{VERSION}.nupkg",
        directory / f"LokoBridge.Contracts.{VERSION}.snupkg",
        directory / f"LokoBridge.Client.{VERSION}.nupkg",
        directory / f"LokoBridge.Client.{VERSION}.snupkg",
    ]
    for path in expected:
        if not path.is_file():
            raise RuntimeError(f"Missing NuGet artifact: {path.name}")
        zip_entries(path)

    contracts = zip_entries(expected[0])
    required_contract_entries = {
        "contentFiles/any/any/contracts/v1/lokobridge.openapi.yaml",
        "contentFiles/any/any/contracts/v1/examples/discovery.json",
        "contentFiles/any/any/contracts/v1/schemas/discovery.schema.json",
        "buildTransitive/LokoBridge.Contracts.props",
        "LICENSE",
        "README.md",
    }
    missing = required_contract_entries - contracts.keys()
    if missing:
        raise RuntimeError(f"Contracts package is missing: {sorted(missing)}")

    client = zip_entries(expected[2])
    root = nuspec(client, "LokoBridge.Client")
    namespace = {"n": "http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd"}
    dependency = root.find(".//n:dependency[@id='LokoBridge.Contracts']", namespace)
    if dependency is None or dependency.get("version") != f"[{VERSION}]":
        found = None if dependency is None else dependency.get("version")
        raise RuntimeError(f"Client dependency must be exact [{VERSION}], got {found!r}")
    return expected


def verify_python(directory: Path) -> list[Path]:
    wheel = directory / f"lokobridge_client-{VERSION}-py3-none-any.whl"
    sdist = directory / f"lokobridge_client-{VERSION}.tar.gz"
    if not wheel.is_file() or not sdist.is_file():
        raise RuntimeError("Missing Python wheel or source distribution.")
    wheel_files = zip_entries(wheel, PYTHON_FORBIDDEN_BYTES)
    expected_wheel_files = PYTHON_RUNTIME_FILES | PYTHON_DIST_INFO_FILES
    if wheel_files.keys() != expected_wheel_files:
        missing = sorted(expected_wheel_files - wheel_files.keys())
        unexpected = sorted(wheel_files.keys() - expected_wheel_files)
        raise RuntimeError(f"Unexpected Python wheel contents; missing={missing}, unexpected={unexpected}")
    metadata_name = f"lokobridge_client-{VERSION}.dist-info/METADATA"
    metadata = wheel_files.get(metadata_name, b"").decode("utf-8")
    if "Name: lokobridge-client" not in metadata or f"Version: {VERSION}" not in metadata:
        raise RuntimeError("Python wheel name or version metadata is incorrect.")
    if re.search(r"^Requires-Dist:", metadata, re.MULTILINE):
        raise RuntimeError("Python wheel unexpectedly declares a runtime dependency.")
    if "License-Expression: LicenseRef-Proprietary" not in metadata:
        raise RuntimeError("Python wheel licence metadata is incorrect.")
    public_repository = "https://github.com/NovoLokoLabs/lokobridge-client"
    if f"Project-URL: Homepage, {public_repository}" not in metadata:
        raise RuntimeError("Python wheel is missing its public homepage metadata.")
    if f"Project-URL: Source, {public_repository}" not in metadata:
        raise RuntimeError("Python wheel is missing its public source metadata.")
    if f"Project-URL: Issues, {public_repository}/issues" not in metadata:
        raise RuntimeError("Python wheel is missing its public issue-tracker metadata.")
    if "Project-URL: Documentation, https://pypi.org/project/lokobridge-client/" not in metadata:
        raise RuntimeError("Python wheel is missing its public documentation metadata.")
    if "lokobridge_client/protocol-metadata.json" not in wheel_files:
        raise RuntimeError("Python wheel is missing protocol metadata.")
    source_files = tar_entries(sdist)
    root = f"lokobridge_client-{VERSION}/"
    for name in source_files:
        if not name.startswith(root):
            raise RuntimeError(f"Python source distribution has an unexpected root: {name}")
        relative = name.removeprefix(root)
        if not relative.startswith("contracts/v1/"):
            for marker in PYTHON_FORBIDDEN_BYTES:
                if marker in source_files[name]:
                    raise RuntimeError(f"Private repository URL outside approved contracts: {relative}")
        allowed = (
            relative in SDIST_ROOT_FILES
            or relative.removeprefix("src/") in PYTHON_RUNTIME_FILES
            or (
                relative.startswith("src/lokobridge_client.egg-info/")
                and relative.rsplit("/", 1)[-1] in SDIST_EGG_INFO_FILES
            )
            or (
                relative.startswith("contracts/v1/")
                and PurePosixPath(relative).suffix.lower() in {".json", ".yaml"}
            )
        )
        if not allowed:
            raise RuntimeError(f"Unexpected Python source-distribution entry: {relative}")
    suffix = f"lokobridge_client-{VERSION}/contracts/v1/lokobridge.openapi.yaml"
    if suffix not in source_files:
        raise RuntimeError("Python source distribution is missing the OpenAPI contract.")
    if not any(name.endswith("/contracts/v1/examples/discovery.json") for name in source_files):
        raise RuntimeError("Python source distribution is missing golden fixtures.")
    provenance = f"lokobridge_client-{VERSION}/SOURCE_PROVENANCE.json"
    if "SOURCE_PROVENANCE.json" in SDIST_ROOT_FILES and provenance not in source_files:
        raise RuntimeError("Python source distribution is missing SOURCE_PROVENANCE.json.")
    if provenance in source_files:
        sdist_license = source_files[f"lokobridge_client-{VERSION}/LICENSE"]
        wheel_license = wheel_files[f"lokobridge_client-{VERSION}.dist-info/licenses/LICENSE"]
        if sdist_license != wheel_license:
            raise RuntimeError("Public wheel and source distribution licences do not match.")
        for marker in PUBLIC_LICENSE_MARKERS:
            if marker not in sdist_license:
                raise RuntimeError(f"Public package licence is missing required term: {marker!r}")
    return [wheel, sdist]


def verify_reproducible(primary: Path, repro: Path) -> None:
    for name in (
        f"LokoBridge.Contracts.{VERSION}.nupkg",
        f"LokoBridge.Contracts.{VERSION}.snupkg",
        f"LokoBridge.Client.{VERSION}.nupkg",
        f"LokoBridge.Client.{VERSION}.snupkg",
    ):
        left, right = primary / name, repro / name
        if not right.is_file() or normalized_nuget_payload(left) != normalized_nuget_payload(right):
            raise RuntimeError(f".NET package payload is not deterministic: {name}")
    print("VERIFIED deterministic .NET DLL, XML, PDB and package payloads")
    print("INFO NuGet-generated relationship IDs and ZIP container bytes are intentionally excluded")


def normalized_nuget_payload(path: Path) -> str:
    """Hash stable package payloads while excluding NuGet-generated relationship IDs."""
    entries = zip_entries(path)
    digest = hashlib.sha256()
    normalized: list[tuple[str, bytes]] = []
    for name, data in entries.items():
        if name == "_rels/.rels":
            continue
        if name.startswith("package/services/metadata/core-properties/") and name.endswith(".psmdcp"):
            name = "package/services/metadata/core-properties/package.psmdcp"
        normalized.append((name, data))
    for name, data in sorted(normalized):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nuget-dir", type=Path)
    parser.add_argument("--python-dir", type=Path, required=True)
    parser.add_argument("--repro-dir", type=Path)
    args = parser.parse_args()

    artifacts = verify_python(args.python_dir)
    if args.nuget_dir:
        artifacts = verify_nuget(args.nuget_dir) + artifacts
    if args.repro_dir:
        if not args.nuget_dir:
            parser.error("--repro-dir requires --nuget-dir")
        verify_reproducible(args.nuget_dir, args.repro_dir)
    for path in artifacts:
        print(f"SHA256 {sha256(path)}  {path.name}")
    print(f"VERIFIED {len(artifacts)} package artifacts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
