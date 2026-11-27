"""Revision-scoped Illustrator page item UUIDs with explicit fallback status."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class UUIDStatus(StrEnum):
    NATIVE = "native"
    FALLBACK_REQUIRED = "fallback_required"
    LOOKUP_FAILED = "lookup_failed"


@dataclass(frozen=True)
class ItemIdentity:
    document_id: str
    revision: str
    item_uuid: str | None
    human_name: str | None = field(default=None, compare=False)
    uuid_status: UUIDStatus = field(default=UUIDStatus.NATIVE, compare=False)

    def __post_init__(self):
        if not self.document_id or not self.revision:
            raise ValueError("Document identity and revision are required")
        if self.uuid_status == UUIDStatus.NATIVE and not self.item_uuid:
            raise ValueError("Native item identity needs an Illustrator UUID")

    @property
    def key(self) -> tuple[str, str, str] | None:
        if self.uuid_status == UUIDStatus.NATIVE and self.item_uuid:
            return self.document_id, self.revision, self.item_uuid
        return None


@dataclass(frozen=True)
class UUIDLookup:
    status: UUIDStatus
    item: Any = None
    detail: str | None = None


def capture_identity(document_id: str, revision: str, item: Any, human_name: str | None = None) -> ItemIdentity:
    try:
        raw_uuid = item.Uuid
    except Exception as error:
        if not _missing_member(error):
            raise
        raw_uuid = None
    item_uuid = raw_uuid.strip() if isinstance(raw_uuid, str) else ""
    status = UUIDStatus.NATIVE if item_uuid else UUIDStatus.FALLBACK_REQUIRED
    return ItemIdentity(document_id, revision, item_uuid or None, human_name, status)


def resolve_identity(document: Any, identity: ItemIdentity, *, document_id: str, revision: str) -> UUIDLookup:
    """Match the native UUID within the caller's confirmed document revision."""
    if (identity.document_id, identity.revision) != (document_id, revision):
        return UUIDLookup(UUIDStatus.LOOKUP_FAILED, detail="Document identity or revision changed")
    if identity.item_uuid is None:
        return UUIDLookup(UUIDStatus.FALLBACK_REQUIRED, detail="The host did not expose an item UUID")
    try:
        lookup = document.GetPageItemFromUuid
        item = lookup(identity.item_uuid)
        if item is not None and str(item.Uuid).casefold() == identity.item_uuid.casefold():
            return UUIDLookup(UUIDStatus.NATIVE, item)
        return UUIDLookup(UUIDStatus.LOOKUP_FAILED, detail="The host did not return the requested UUID")
    except Exception as error:
        if _missing_member(error):
            return UUIDLookup(UUIDStatus.FALLBACK_REQUIRED, detail="The host did not expose UUID lookup")
        return UUIDLookup(UUIDStatus.LOOKUP_FAILED, detail=f"{type(error).__name__}: {error}")


def _missing_member(error: Exception) -> bool:
    return isinstance(error, AttributeError) or getattr(error, "hresult", None) in (-2147352573, -2147352570)
