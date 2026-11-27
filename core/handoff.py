"""Write and verify the local desktop-handoff-icd/v1 interchange manifest."""

from __future__ import annotations

import json
import re
from pathlib import Path, PureWindowsPath
from typing import Literal

from pydantic import Field, field_validator, model_validator

from core.prepress_model import Sha256
from core.session import DiskToken, create_staging_file, publish_atomic
from profiles.loader import Name, StrictModel

SCHEMA = "desktop-handoff-icd/v1"


def _parts(value: str) -> list[str]:
    parts = value.split("/")
    if any(not part or part in (".", "..") or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
           for part in parts) or re.search(r'[\x00-\x1f\x7f\\:*?"<>|]', value):
        raise ValueError(f"Use a portable relative artifact path: {value!r}")
    return parts


class HandoffArtifact(StrictModel):
    path: str
    sha256: Sha256
    size: int = Field(ge=0)
    engines: dict[Name, Name] = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def check_path(cls, value: str) -> str:
        _parts(value)
        return value


class HandoffManifest(StrictModel):
    schema_version: Literal["desktop-handoff-icd/v1"] = Field(alias="schema")
    artifacts: list[HandoffArtifact] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_artifacts(self):
        if len({entry.path.casefold() for entry in self.artifacts}) != len(self.artifacts):
            raise ValueError("Manifest paths must be unique")
        return self


def _artifact_token(base: Path, relative: str) -> DiskToken:
    requested = base.joinpath(*_parts(relative))
    resolved = requested.resolve(strict=True)
    if not resolved.is_relative_to(base):
        raise ValueError(f"Artifact escapes its handoff directory: {relative!r}")
    token = DiskToken.capture(resolved)
    if Path(token.path) != resolved or requested.resolve(strict=True) != resolved:
        raise ValueError(f"Artifact location changed during verification: {relative!r}")
    return token


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate handoff key: {key!r}")
        result[key] = value
    return result


def write_handoff(manifest_path: str | Path, base_dir: str | Path,
                  artifacts: dict[str, dict[str, str]]) -> dict:
    """Record checksums and per-artifact engine versions in a new JSON file."""
    base = Path(base_dir).resolve(strict=True)
    entries = []
    for relative, engines in sorted(artifacts.items()):
        token = _artifact_token(base, relative)
        entries.append(HandoffArtifact(path=relative, sha256=token.sha256, size=token.size, engines=engines))
    manifest = HandoffManifest(schema=SCHEMA, artifacts=entries)
    staged = create_staging_file(manifest_path)
    try:
        staged.write_text(manifest.model_dump_json(by_alias=True, indent=2) + "\n", encoding="utf-8")
        read_handoff(staged, base)
        publish_atomic(DiskToken.capture(staged), manifest_path)
    finally:
        staged.unlink(missing_ok=True)
    return manifest.model_dump(by_alias=True)


def read_handoff(manifest_path: str | Path, base_dir: str | Path) -> dict:
    """Parse strictly, resolve every path under base_dir and verify every hash."""
    base = Path(base_dir).resolve(strict=True)
    raw = json.loads(Path(manifest_path).read_text(encoding="utf-8"), object_pairs_hook=_no_duplicate_keys)
    manifest = HandoffManifest.model_validate(raw)
    for entry in manifest.artifacts:
        token = _artifact_token(base, entry.path)
        if (token.sha256, token.size) != (entry.sha256, entry.size):
            raise ValueError(f"Manifest fingerprint mismatch: {entry.path!r}")
    return manifest.model_dump(by_alias=True)
