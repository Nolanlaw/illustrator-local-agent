"""Revision checks and same-volume, no-overwrite file publication."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path


class RevisionConflictError(RuntimeError):
    code = "REVISION_CONFLICT"

    def __init__(self, detail: str):
        super().__init__(f"{self.code}: {detail}")


def _stat_signature(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class DiskToken:
    path: str
    size: int
    mtime_ns: int
    sha256: str
    device: int
    file_id: int

    @classmethod
    def capture(cls, path: str | Path) -> DiskToken:
        requested = Path(path)
        resolved = requested.resolve(strict=True)
        named_before = resolved.stat()
        if not stat.S_ISREG(named_before.st_mode):
            raise ValueError("A disk revision token needs a regular file")
        with resolved.open("rb") as file:
            before = os.fstat(file.fileno())
            digest = hashlib.file_digest(file, "sha256").hexdigest()
            after = os.fstat(file.fileno())
        if (_stat_signature(before) != _stat_signature(after)
                # Windows stat and fstat can report different ctime semantics.
                or before.st_ctime_ns != after.st_ctime_ns
                or _stat_signature(named_before) != _stat_signature(after)
                or _stat_signature(after) != _stat_signature(requested.stat())
                or resolved != requested.resolve(strict=True)):
            raise RevisionConflictError("file changed while its revision was being captured")
        return cls(str(resolved), after.st_size, after.st_mtime_ns, digest, after.st_dev, after.st_ino)

    def same_artifact(self, other: DiskToken) -> bool:
        """Match a file across a same-volume rename or hard link."""
        return bool(self.file_id) and (
            self.device, self.file_id, self.size, self.mtime_ns, self.sha256
        ) == (
            other.device, other.file_id, other.size, other.mtime_ns, other.sha256
        )


@dataclass(frozen=True)
class HostToken:
    document_id: str
    generation: int
    saved: bool | None


def verify_expected_revision(
    expected_disk: DiskToken, actual_disk: DiskToken, expected_host: HostToken, actual_host: HostToken,
) -> None:
    """Call under the caller's host mutation lock using freshly observed tokens.

    An already dirty document can change again without changing its saved flag.
    """
    if expected_disk != actual_disk:
        raise RevisionConflictError("the source file revision changed")
    if expected_host != actual_host:
        raise RevisionConflictError("the host document, generation or saved state changed")
    if actual_host.saved is not True:
        raise RevisionConflictError("the host document must have an observable saved revision")


def destination_path(path: str | Path) -> Path:
    """Resolve the parent without following a symlink in the destination name."""
    path = Path(path)
    if not path.name or path.name == "..":
        raise ValueError("Provide an output file path")
    return path.parent.resolve(strict=True) / path.name


def create_staging_file(destination: str | Path) -> Path:
    """Reserve an empty private file in the destination directory for the caller."""
    final = destination_path(destination)
    fd, filename = tempfile.mkstemp(prefix=".illustrator-stage-", suffix=final.suffix, dir=final.parent)
    os.close(fd)
    return Path(filename)


def publish_atomic(candidate: DiskToken, destination: str | Path) -> DiskToken:
    """Publish the captured candidate at a new filename, or raise on conflict."""
    final = destination_path(destination)
    if not candidate.file_id:
        raise ValueError("The staging filesystem did not provide a file identity")
    if Path(candidate.path) == final:
        raise ValueError("The destination must be different from the staging file")
    if final.parent.stat().st_dev != candidate.device:
        raise ValueError("The candidate and destination must be on the same volume")
    if DiskToken.capture(candidate.path) != candidate:
        raise RevisionConflictError("the staged candidate changed before publication")

    if os.name == "nt":
        os.rename(candidate.path, final)  # Windows rename fails if final already exists.
    else:
        os.link(candidate.path, final, follow_symlinks=False)
    published = DiskToken.capture(final)
    if not candidate.same_artifact(published):
        raise RevisionConflictError("the published file does not match the staged candidate")
    if os.name != "nt":
        Path(candidate.path).unlink()
    return published
