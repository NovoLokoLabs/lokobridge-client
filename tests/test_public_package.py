from __future__ import annotations

import hashlib
import json
import re
import tomllib
import unittest
from pathlib import Path

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())
GENERATED_PARTS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_exported_payload(path: Path) -> bool:
    relative = path.relative_to(ROOT)
    return not any(part in GENERATED_PARTS or part.endswith(".egg-info") for part in relative.parts)


class PublicPackageTests(unittest.TestCase):
    def test_public_metadata_is_exact_and_dependency_free(self) -> None:
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        repository = "https://github.com/NovoLokoLabs/lokobridge-client"
        self.assertEqual("lokobridge-client", project["name"])
        self.assertEqual("1.0.0", project["version"])
        self.assertEqual([], project["dependencies"])
        self.assertEqual("LicenseRef-Proprietary", project["license"])
        self.assertEqual(repository, project["urls"]["Homepage"])
        self.assertEqual(repository, project["urls"]["Source"])
        self.assertEqual(f"{repository}/issues", project["urls"]["Issues"])

    def test_source_provenance_covers_every_exported_payload(self) -> None:
        manifest_path = ROOT / "SOURCE_PROVENANCE.json"
        provenance = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual("NovoLokoLabs/LokoBridge", provenance["sourceRepository"])
        self.assertRegex(provenance["sourceCommit"], r"^[0-9a-f]{40}$")
        self.assertEqual("lokobridge-client", provenance["packageName"])
        self.assertEqual("1.0.0", provenance["packageVersion"])
        self.assertRegex(provenance["exportedAtUtc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        actual = {
            path.relative_to(ROOT).as_posix(): sha256(path)
            for path in ROOT.rglob("*")
            if path.is_file() and is_exported_payload(path) and path != manifest_path
        }
        self.assertEqual(actual, provenance["files"])

    def test_public_license_grants_only_unmodified_interoperability_use(self) -> None:
        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        for permitted in ("download", "install", "execute", "use unmodified copies", "lawful interoperability"):
            self.assertIn(permitted, license_text)
        for prohibited in (
            "may not modify",
            "create derivative works",
            "redistribute",
            "sublicense",
            "sell",
            "repackage",
            "remove,\nobscure, or alter",
        ):
            self.assertIn(prohibited, license_text)
        self.assertIn("grants no rights in any model, voice, media, application, host", license_text)
        self.assertIn('PROVIDED "AS IS", WITHOUT WARRANTY', license_text)
        self.assertIn("Source visibility does not make this package open source", license_text)

    def test_workflows_are_pinned_and_release_is_tag_only(self) -> None:
        workflows = list((ROOT / ".github" / "workflows").glob("*.yml"))
        self.assertEqual({"ci.yml", "release.yml"}, {path.name for path in workflows})
        for path in workflows:
            text = path.read_text(encoding="utf-8")
            for action in re.findall(r"uses:\s+([^\s#]+)", text):
                self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$", f"unpinned action in {path.name}: {action}")

        release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn('- "python-v*"', release)
        self.assertIn('test "$GITHUB_REF_NAME" = "python-v1.0.0"', release)
        self.assertIn("git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main", release)
        self.assertIn('test "$(git rev-parse origin/main)" = "$GITHUB_SHA"', release)
        self.assertNotIn("pull_request:", release)
        self.assertNotIn("workflow_dispatch:", release)
        self.assertIn("name: pypi", release)
        self.assertIn("id-token: write", release)
        self.assertNotIn("PYPI_" + "API_TOKEN", release)
        self.assertNotIn("password:", release)
        self.assertNotIn("username:", release)
        self.assertEqual(1, release.count("actions/upload-artifact@"))
        self.assertIn("name: lokobridge-client-1.0.0-release", release)
        self.assertIn("mkdir -p release-artifact/packages", release)
        self.assertIn("sha256sum packages/*.whl packages/*.tar.gz | tee dist-sha256.txt", release)
        self.assertIn("path: release-artifact/", release)
        self.assertNotIn("dist/dist-sha256.txt", release)
        publish = release.split("\n  publish:\n", 1)[1]
        self.assertNotIn("python -m build", publish)
        self.assertIn("sha256sum --check dist-sha256.txt", publish)
        self.assertLess(publish.index("sha256sum --check"), publish.index("pypa/gh-action-pypi-publish@"))
        self.assertIn('test "$(find packages -mindepth 1 -maxdepth 1 -type f | wc -l)" -eq 2', publish)
        self.assertIn("-type f -name '*.whl' | wc -l)\" -eq 1", publish)
        self.assertIn("-type f -name '*.tar.gz' | wc -l)\" -eq 1", publish)
        self.assertIn("! -name '*.whl' ! -name '*.tar.gz' -print -quit", publish)
        self.assertIn("packages-dir: release-artifact/packages", publish)
        self.assertNotIn("packages-dir: release-artifact\n", publish)

    def test_public_tree_contains_no_sensitive_or_unrelated_material(self) -> None:
        forbidden_paths = {".env", "endpoint-v1.json", "omnivoice_worker.py"}
        forbidden_parts = {".git", "bin", "obj", "models", "presets", "audio", "dotnet"}
        forbidden_bytes = (
            b"C:" + b"\\Users\\",
            b"C:" + b"/" + b"Users/",
            b"M:" + b"\\",
            b"/" + b"home/",
            b"/" + b"Users/",
            b"github_" + b"pat_",
            b"gh" + b"p_",
            b"PYPI_" + b"API_TOKEN",
            b"LOKOBRIDGE_" + b"DEPLOY_KEY",
            b"BEGIN " + b"PRIVATE KEY",
        )
        for path in ROOT.rglob("*"):
            if not path.is_file() or not is_exported_payload(path):
                continue
            relative = path.relative_to(ROOT)
            self.assertNotIn(relative.name, forbidden_paths)
            self.assertFalse(forbidden_parts.intersection(part.lower() for part in relative.parts), relative)
            data = path.read_bytes()
            for marker in forbidden_bytes:
                self.assertNotIn(marker, data, f"{marker!r} in {relative}")
            if not relative.as_posix().startswith("contracts/v1/"):
                self.assertNotIn(b"github.com/NovoLokoLabs/" + b"LokoBridge", data, relative)


if __name__ == "__main__":
    unittest.main()
