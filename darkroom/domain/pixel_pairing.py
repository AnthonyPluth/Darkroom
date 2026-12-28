from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy.orm import Session

from darkroom.domain import pixels, transport, transport_status
from darkroom.providers import syncthing
from darkroom.storage.models import PixelTransport

FolderState = Literal["accepted", "not_accepted", "unknown"]
FOLDER_STATES: dict[str, FolderState] = {syncthing.REMOTE_VALID: "accepted", syncthing.REMOTE_NOT_SHARING: "not_accepted"}
NOT_FOUND = 404


@dataclass(frozen=True)
class Approved:
    folder: str
    device: str = field(repr=False)
    shared: bool


@dataclass(frozen=True)
class Paired:
    connected: bool
    folder: FolderState
    last_seen: float | None

    def as_dict(self) -> dict[str, object]:
        return {"connected": self.connected, "folder": self.folder, "last_seen": self.last_seen}


def approved(opened: Session, pixel_id: int) -> Approved | None:
    device = transport_status.canonical(pixels.get(opened, pixel_id).syncthing_device_id)
    row = opened.get(PixelTransport, pixel_id)
    error = None if row is None else row.error
    if device is None or error in transport.ID_PROBLEMS:
        return None
    return Approved(transport.folder_of(pixel_id), device, error is None)


def folder_state(client: syncthing.Client, found: Approved) -> FolderState:
    if not found.shared:
        return "unknown"
    try:
        folder = client.folder(found.folder)
        if folder.paused or found.device not in folder.devices:
            return "unknown"
        return FOLDER_STATES.get(client.completion(found.folder, found.device).remote_state, "unknown")
    except syncthing.SyncthingFailed as error:
        if error.status == NOT_FOUND:
            return "unknown"
        raise


def paired(client: syncthing.Client, found: Approved) -> Paired:
    connection = client.connections().get(found.device)
    seen = client.device_stats().get(found.device)
    connected = connection is not None and connection.connected
    return Paired(connected, folder_state(client, found) if connected else "unknown", None if seen is None else transport.instant(seen.last_seen))
