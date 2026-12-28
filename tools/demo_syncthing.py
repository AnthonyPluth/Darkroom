from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import Engine

import run
from darkroom import config, tls
from darkroom.domain import transport, transport_status
from darkroom.providers import syncthing
from darkroom.storage import db
from darkroom.storage.models import Pixel, PixelTransport
from tests.fakes.syncthing import FakeSyncthing, Received

KEY = "demo-syncthing-key-not-real"
SOCKET_NAME = "syncthing.sock"
SOCKET_FOLDER_NAME = "run"
LONGEST_SOCKET_PATH = 107
OWN_ID = syncthing.device_id_of_certificate(b"made-up certificate of the demo's Darkroom")
PHONE_ID = syncthing.device_id_of_certificate(b"made-up certificate of a demo phone waiting to pair")
PHONE_NAME = "Pixel 9a"
PHONE_ADDRESS = "192.0.2.10:22000"
PHONE_SEEN = "2026-06-15T11:59:00Z"
PENDING = "/rest/cluster/pending/devices"


class Holder(unittest.TestCase):
    def runTest(self) -> None:
        pass


class DemoSyncthing(FakeSyncthing):
    def __init__(self, socket_path: str, engine: Engine):
        super().__init__(Holder(), KEY, OWN_ID, socket_path)
        self.engine = engine
        self.waiting_reads = 0
        self.phone_paired = False

    def phone_held(self) -> bool:
        with db.session(self.engine) as opened:
            return opened.execute(select(Pixel.id).where(Pixel.syncthing_device_id == PHONE_ID).limit(1)).first() is not None

    def report_pixels(self) -> bool:
        with db.session(self.engine) as opened:
            rows = opened.execute(select(Pixel, PixelTransport).join(PixelTransport, PixelTransport.pixel_id == Pixel.id).where(PixelTransport.error.is_(None))).all()
        reported = [(transport.folder_of(pixel.id), device, row) for pixel, row in rows if (device := transport_status.canonical(pixel.syncthing_device_id)) is not None]
        self.folders = {folder: self.stored_folder({"id": folder, "path": f"/{folder}", "type": syncthing.SEND_ONLY, "paused": False, "devices": [{"deviceID": device}]})
                        for folder, device, _ in reported}
        self.connections = {device: {"connected": row.connected, "type": "tcp-client" if row.connected else ""} for _, device, row in reported}
        self.stats = {device: {"lastSeen": datetime.fromtimestamp(row.last_seen or 0, UTC).isoformat()} for _, device, row in reported}
        self.completions = {(folder, device): {"completion": row.completion or 0, "remoteState": row.remote_state or "unknown"} for folder, device, row in reported}
        return any(row.remote_state is not None for _, _, row in reported)

    def answer(self, received: Received) -> tuple[int, object]:
        if (received.method, received.path) == ("GET", PENDING) and received.headers.get("x-api-key") == self.key:
            held = self.phone_held()
            approved_pixel_alone = self.report_pixels()
            if approved_pixel_alone or (self.phone_paired and not held):
                self.waiting_reads = 0
            self.phone_paired = held
            self.waiting_reads += 0 if approved_pixel_alone else 1
            self.pending = {PHONE_ID: {"name": PHONE_NAME, "address": PHONE_ADDRESS, "time": PHONE_SEEN}} if self.waiting_reads > 1 else {}
        return super().answer(received)


def private_folder(folder: Path) -> Path:
    folder.mkdir(mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    return folder


def socket_of(data_dir: Path) -> Path:
    folder = data_dir / SOCKET_FOLDER_NAME
    if len(os.fsencode(folder / SOCKET_NAME)) <= LONGEST_SOCKET_PATH:
        return private_folder(folder) / SOCKET_NAME
    short = Path(tempfile.mkdtemp(prefix="darkroom-demo-"))
    atexit.register(shutil.rmtree, short, True)
    return short / SOCKET_NAME


def hand_key() -> None:
    read, write = os.pipe()
    os.write(write, KEY.encode("ascii"))
    os.close(write)
    os.environ["DARKROOM_SYNCTHING_KEY_FD"] = str(read)


def start(data_dir: Path) -> DemoSyncthing:
    path = socket_of(data_dir)
    path.unlink(missing_ok=True)
    fake = DemoSyncthing(str(path), db.make_engine(db.database_url(config.load())))
    config.SYNCTHING_SOCKET = path
    tls.SOCKET_FOLDER = path.parent
    hand_key()
    return fake


def main() -> int:
    start(Path(os.environ["DARKROOM_DATA_DIR"]))
    return run.serve()


if __name__ == "__main__":
    sys.exit(main())
