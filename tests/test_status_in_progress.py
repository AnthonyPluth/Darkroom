import unittest
import uuid
from unittest import mock

from sqlalchemy import insert, update

from darkroom.domain import in_progress, managed_upload
from darkroom.domain import status as overview
from darkroom.domain.ingest import finish_export
from darkroom.storage import db
from darkroom.storage.models import (Export, ExportPart, ImportRun, ManagedAssetVersion, ManagedBackfillItem, MediaItem, Person, TakeoutEntry, Transfer, TransferCameraMove,
                                     TransferItem)
from tests.api_world import ApiCase
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_managed_ingest import ManagedWorld
from tests.test_offset_release import OLD_RULE, clock_photo
from tests.test_transfer_start import Statements

CAMERA = "CANARYCAMERA-Example-ProCam-7"
PART_FILE = "takeout-CANARYPARTFILE-001.zip"
PHOTO_NAME = "Takeout/Google Photos/CANARYPHOTONAME.jpg"
SEALED_KEY = "CANARYSEALEDKEY-not-a-real-key"
PHOTO_PATH = "jo-example/originals/immich/CANARYPHOTOPATH.jpg"


class InProgressCase(ApiCase):
    def setUp(self):
        super().setUp()
        self.jo, self.sam = self.person("Jo Example"), self.person("Sam Example")
        self.account_id = self.account(self.jo["id"])["id"]

    def listed(self):
        status, reply = self.call("GET", "/api/status")
        self.assertEqual(status, 200)
        return reply["in_progress"]

    def kinds(self):
        return [card["kind"] for card in self.listed()]

    def transfer(self, states, state="active"):
        with db.session(self.engine, writing=True) as opened:
            made = Transfer(source_person_id=self.jo["id"], target_person_id=self.sam["id"], state=state, created_at=1.0, updated_at=1.0)
            opened.add(made)
            opened.flush()
            rows = [{"transfer_id": made.id, "source_person_id": self.jo["id"], "source_asset_id": str(uuid.uuid4()), "source_sha1": "1" * 40, "state": each,
                     "reason": "why" if each == "refused" else None, "trash_requested_at": 1.0 if each in ("trash_requested", "trashed") else None, "trashed_at": 1.0 if each == "trashed" else None,
                     "created_at": 1.0, "updated_at": 1.0} for each in states]
            opened.execute(insert(TransferItem), rows)
            return made.id

    def export(self, status, part_count, parts, created_at=86_400.0 * 30):
        with db.session(self.engine, writing=True) as opened:
            made = Export(account_id=self.account_id, kind="manual", status=status, part_count=part_count, created_at=created_at)
            opened.add(made)
            opened.flush()
            for number, fields in enumerate(parts, start=1):
                opened.add(ExportPart(export_id=made.id, number=number, filename=PART_FILE if fields.get("status") == "done" else None, **fields))
            return made.id

    def entries(self, export_id, number, done, listed, kind="media"):
        with db.session(self.engine, writing=True) as opened:
            rows = [{"export_id": export_id, "part_number": number, "name": f"{PHOTO_NAME}-{kind}-{index}", "kind": kind, "bytes": 1, "crc32": index,
                     "outcome": "placed" if index < done else "listed", "listed_at": 1.0} for index in range(done + listed)]
            opened.execute(insert(TakeoutEntry), rows)

    def set_transfer(self, transfer_id, **values):
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(Transfer).where(Transfer.id == transfer_id).values(**values))

    def move(self, state="resolving", found=0, reason=None):
        with db.session(self.engine, writing=True) as opened:
            made = TransferCameraMove(source_person_id=self.jo["id"], target_person_id=self.sam["id"], camera_id=CAMERA, state=state, found=found, reason=reason,
                                      created_at=1.0, updated_at=1.0)
            opened.add(made)
            opened.flush()
            return made.id

    def library(self, count, prefix="a"):
        with db.session(self.engine, writing=True) as opened:
            rows = [{"person_id": self.jo["id"], "source": "phone", "path": f"{self.jo['slug']}/originals/immich/{prefix}{index}.jpg", "sha1": f"{prefix}{index:039d}", "bytes": 1,
                     "gps_source": "none", "time_source": "exif_offset", "indexed_at": 1.0} for index in range(count)]
            opened.execute(insert(MediaItem), rows)

    def backfill(self, on):
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(Person).where(Person.id == self.jo["id"]).values(managed_backfill="on" if on else "off"))

    def settle(self, outcome="mapped", reason=None, limit=None):
        with db.session(self.engine, writing=True) as opened:
            items = opened.query(MediaItem.id).filter(MediaItem.person_id == self.jo["id"]).order_by(MediaItem.id).all()
            taken = {row.item_id for row in opened.query(ManagedBackfillItem.item_id)}
            for (item_id,) in [item for item in items if item[0] not in taken][:limit]:
                version = None
                if outcome == "mapped":
                    version = ManagedAssetVersion(person_id=self.jo["id"], owner_id="owner", asset_id=str(uuid.uuid4()), sha1="3" * 40, kind="IMAGE", metadata_snapshot="{}",
                                                  seen_at=1.0)
                    opened.add(version)
                    opened.flush()
                opened.add(ManagedBackfillItem(person_id=self.jo["id"], item_id=item_id, outcome=outcome, reason=reason, checked_at=1.0, since=1.0,
                                               version_id=None if version is None else version.id))


class TransferCardTests(InProgressCase):
    def test_an_unfinished_transfer_shows_its_receiver_and_counts_and_is_gone_once_finished(self):
        made = self.transfer(["trashed"] * 3 + ["refused"] + ["planned", "verified", "trash_requested"])
        self.assertEqual(self.listed(), [{"kind": "transfer", "id": made, "recipient": "Sam Example", "moved": 3, "failed": 1, "total": 7}])
        self.set_transfer(made, state="finished")
        self.assertEqual(self.listed(), [])

    def test_every_persons_transfers_are_listed_not_only_the_signed_in_persons(self):
        mine = self.transfer(["planned"])
        with db.session(self.engine, writing=True) as opened:
            other = Transfer(source_person_id=self.sam["id"], target_person_id=self.jo["id"], created_at=1.0, updated_at=1.0)
            opened.add(other)
            opened.flush()
            opened.add(TransferItem(transfer_id=other.id, source_person_id=self.sam["id"], source_asset_id=str(uuid.uuid4()), source_sha1="2" * 40, created_at=1.0, updated_at=1.0))
            other_id = other.id
        self.assertEqual([(card["id"], card["recipient"]) for card in self.listed()], [(mine, "Sam Example"), (other_id, "Jo Example")])


class FindingCardTests(InProgressCase):
    def test_a_move_still_finding_photos_shows_how_many_and_a_waiting_move_carries_its_reason(self):
        finding = self.move(found=3500)
        waiting = self.move(found=0, reason="Waiting, will try again: Immich could not be reached")
        self.move(state="done", found=12)
        self.move(state="failed", found=4, reason="Immich answered 502")
        self.assertEqual(self.listed(), [{"kind": "finding", "id": finding, "recipient": "Sam Example", "found": 3500, "reason": None},
                                         {"kind": "finding", "id": waiting, "recipient": "Sam Example", "found": 0,
                                          "reason": "Waiting, will try again: Immich could not be reached"}])
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(TransferCameraMove).values(state="done"))
        self.assertEqual(self.listed(), [])


class ImportCardTests(InProgressCase):
    def test_a_part_being_imported_shows_its_number_and_the_photos_done_in_it_and_is_gone_once_ingested(self):
        made = self.export("downloading", 5, [{"status": "done", "ingest_state": "ingested"}, {"status": "done", "ingest_state": "ingesting", "entries": 30, "entries_done": 12}]
                           + [{"status": "pending"}] * 3)
        self.entries(made, 2, done=8, listed=17)
        self.entries(made, 2, done=4, listed=1, kind="sidecar")
        self.entries(made, 1, done=40, listed=0)
        (card,) = [card for card in self.listed() if card["kind"] == "import"]
        self.assertEqual(card, {"kind": "import", "id": made, "created_at": 86_400.0 * 30, "part": 2, "parts": 5, "photos_done": 8, "photos": 25, "finishing": None})
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(ExportPart).where(ExportPart.export_id == made).values(ingest_state="ingested"))
        self.assertNotIn("import", self.kinds())

    def test_a_part_whose_entries_are_not_listed_yet_has_no_photo_counts(self):
        made = self.export("importing", 1, [{"status": "done", "ingest_state": "ingesting"}])
        self.assertEqual(self.listed(), [{"kind": "import", "id": made, "created_at": 86_400.0 * 30, "part": 1, "parts": 1, "photos_done": None, "photos": None,
                                          "finishing": None}])

    def test_an_export_being_finished_shows_its_phase_and_one_that_is_not_ingesting_or_finishing_is_not_listed(self):
        finishing = self.export("importing", 2, [{"status": "done", "ingest_state": "ingested"}] * 2)
        idle = self.export("downloaded", 1, [{"status": "done", "ingest_state": "queued"}])
        done = self.export("imported", 1, [{"status": "done", "ingest_state": "ingested"}])
        with db.session(self.engine, writing=True) as opened:
            opened.add(ImportRun(export_id=finishing, started=1.0, status="done", phase=None))
            opened.add(ImportRun(export_id=finishing, started=2.0, phase="send_to_immich", phase_done=2, phase_total=8))
            opened.add(ImportRun(export_id=done, started=1.0, status="done", phase=None))
            opened.add(ImportRun(export_id=idle, started=1.0, status="failed", phase="judge"))
        self.assertEqual(self.listed(), [{"kind": "import", "id": finishing, "created_at": 86_400.0 * 30, "part": None, "parts": 2, "photos_done": None, "photos": None,
                                          "finishing": {"phase": "send_to_immich", "done": 2, "total": 8}}])
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(ImportRun).where(ImportRun.export_id == finishing).values(status="done"))
            opened.execute(update(Export).where(Export.id == finishing).values(status="imported"))
        self.assertEqual(self.listed(), [])


class DownloadCardTests(InProgressCase):
    def test_an_export_being_downloaded_shows_the_part_and_the_bytes_and_is_gone_once_downloaded(self):
        made = self.export("downloading", 3, [{"status": "done", "bytes": 3_000, "bytes_done": 3_000}, {"status": "downloading", "bytes": 2_000, "bytes_done": 500},
                                              {"status": "pending", "bytes": 1_000}])
        self.assertEqual(self.listed(), [{"kind": "download", "id": made, "created_at": 86_400.0 * 30, "part": 2, "parts": 3, "bytes_done": 3_500, "bytes": 6_000}])
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(ExportPart).where(ExportPart.export_id == made).values(status="done", bytes_done=ExportPart.bytes))
            opened.execute(update(Export).where(Export.id == made).values(status="downloaded"))
        self.assertEqual(self.listed(), [])

    def test_between_parts_the_next_part_is_named_and_without_every_size_listed_there_are_no_bytes(self):
        made = self.export("downloading", 3, [{"status": "done", "bytes": 3_000, "bytes_done": 3_000}, {"status": "pending", "bytes": None}, {"status": "pending"}])
        self.assertEqual(self.listed(), [{"kind": "download", "id": made, "created_at": 86_400.0 * 30, "part": 2, "parts": 3, "bytes_done": None, "bytes": None}])


class BackfillCardTests(InProgressCase):
    def test_a_backfill_that_is_on_with_photos_left_shows_done_left_and_exceptions_and_is_gone_when_none_are_left(self):
        self.library(10)
        self.backfill(on=False)
        self.assertEqual(self.listed(), [])
        self.backfill(on=True)
        self.settle(limit=4)
        self.settle(outcome="exception", reason="missing", limit=2)
        self.assertEqual(self.listed(), [{"kind": "backfill", "id": self.jo["id"], "name": "Jo Example", "done": 4, "left": 4, "exceptions": 2}])
        self.settle()
        self.assertEqual(self.listed(), [])


class HeldCardTests(unittest.TestCase):
    def test_released_held_photos_not_yet_in_immich_are_counted_and_gone_once_committed(self):
        world = ManagedWorld(self)
        with OLD_RULE:
            world.run_managed(clock_photo, parts=1)
        self.assertEqual([card for card in in_progress.listing(world.opened) if card["kind"] == "held"], [])
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            finish_export.finish_ready(world.opened, world.settings, NOW + 100, world.tools)
        world.opened.expire_all()
        self.assertEqual([card for card in in_progress.listing(world.opened) if card["kind"] == "held"], [{"kind": "held", "released": 1}])
        finish_export.finish_ready(world.opened, world.settings, NOW + 200, world.tools)
        world.opened.expire_all()
        self.assertEqual([card for card in in_progress.listing(world.opened) if card["kind"] == "held"], [])


class OrderPrivacyAndCostTests(InProgressCase):
    def household(self, photos):
        self.transfer(["trashed"] * (photos // 2) + ["planned"] * (photos - photos // 2))
        self.move(found=photos)
        ingesting = self.export("downloading", 3, [{"status": "done", "ingest_state": "ingested", "bytes": 10, "bytes_done": 10},
                                                   {"status": "done", "ingest_state": "ingesting", "bytes": 10, "bytes_done": 10},
                                                   {"status": "downloading", "bytes": 10, "bytes_done": 4}])
        self.entries(ingesting, 2, done=photos // 3, listed=photos - photos // 3)
        for _ in range(3):
            self.export("downloading", 2, [{"status": "done", "bytes": 10, "bytes_done": 10}, {"status": "downloading", "bytes": 10, "bytes_done": 1}])
        self.library(photos, prefix=f"p{photos}-")
        self.backfill(on=True)

    def test_the_cards_come_in_the_signed_off_order(self):
        self.household(6)
        self.assertEqual(self.kinds(), ["transfer", "finding", "import", "backfill", "download", "download", "download", "download"])

    def test_the_reply_costs_the_same_number_of_statements_however_many_photos_there_are(self):
        counts = []
        for photos in (10, 10_000):
            with db.session(self.engine, writing=True) as opened:
                for table in (TransferItem, Transfer, TransferCameraMove, TakeoutEntry, ExportPart, Export, ManagedBackfillItem, ManagedAssetVersion, MediaItem):
                    opened.query(table).delete()
            self.household(photos)
            with db.session(self.engine) as opened, Statements(self.engine) as seen:
                reply = overview.overview(opened, 1.0)
            self.assertEqual([card["kind"] for card in reply["in_progress"]][:4], ["transfer", "finding", "import", "backfill"])
            counts.append(seen.count)
        self.assertEqual(counts[0], counts[1])

    def test_no_key_file_name_path_or_camera_name_is_in_the_reply(self):
        self.household(4)
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(Person).values(immich_api_key_sealed=SEALED_KEY))
            opened.execute(update(MediaItem).where(MediaItem.id == opened.query(MediaItem.id).order_by(MediaItem.id).limit(1).scalar_subquery()).values(path=PHOTO_PATH))
        self.replies.clear()
        with no_leaks(self, CAMERA, PART_FILE, "CANARYPHOTONAME", "CANARYPHOTOPATH", SEALED_KEY, replies=self.replies):
            listed = self.listed()
        self.assertEqual(len(listed), 8)


if __name__ == "__main__":
    unittest.main()
