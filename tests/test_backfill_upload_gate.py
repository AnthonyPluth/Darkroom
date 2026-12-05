import ast
import dataclasses
import json
import unittest
import uuid
from pathlib import Path
from unittest import mock

from sqlalchemy import delete, select, update

from darkroom.domain import backfill, backfill_decisions, hold_resolutions, managed_metadata
from darkroom.domain.ingest import finish_export, hold_apply, same_shot_apply
from darkroom.storage.models import Export, ManagedBackfillDecision, ManagedBackfillItem, Person, ManagedHoldResolution, ManagedImportReceipt, ManagedSameShotHold, MediaItem
from tests.import_world import NOW
from tests.test_backfill_actions import drained, row_of
from tests.test_backfill import BackfillWorld
from tests.test_backfill_last_actions import unrecorded_phone, unusable_phone
from tests.test_backfill_last_safety import record_transfer
from tests.test_managed_hold_apply import NAME, without_time

REAL_INTEND = managed_metadata.intend
REAL_TAGS = hold_apply.tags_of
VIDEO = "jo/originals/immich/2024/IMG_7001.MOV"


def no_instant(*args, **kwargs):
    return dataclasses.replace(REAL_INTEND(*args, **kwargs), hold="no_instant", taken_utc=None, latitude=None, longitude=None)


def receipt_of(world, item):
    world.opened.expire_all()
    return world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{item.id}")).one()


def phone_sent(test, action):
    made = {"send_to_immich": lambda: unrecorded_phone(test, in_immich=False), "send_new": lambda: unusable_phone(test, {"library_id": str(uuid.uuid4())})}
    world, phone = made[action]()
    getattr(backfill_decisions, action)(world.opened, row_of(world, phone.id).id, None, NOW + 200)
    world.opened.commit()
    return world, phone


def held(world):
    with mock.patch.object(managed_metadata, "intend", no_instant):
        drained(world)


def held_phone(test, action):
    world, phone = phone_sent(test, action)
    held(world)
    receipt = receipt_of(world, phone)
    test.assertEqual((receipt.state, receipt.metadata_hold, receipt.asset_id), ("prepared", "no_instant", None))
    return world, phone, receipt.id


def held_alone(test):
    world, export = BackfillWorld.ran(test, without_time, 1)
    world.opened.execute(update(Export).where(Export.id == export.id).values(status="expired"))
    world.opened.commit()
    world.backfill()
    item = world.google_only_item(NAME)
    backfill_decisions.send_alone(world.opened, row_of(world, item.id).id, None, NOW + 200)
    world.opened.commit()
    drained(world)
    receipt = receipt_of(world, item)
    test.assertEqual((receipt.state, receipt.metadata_hold), ("prepared", "no_instant"))
    return world, item, receipt.id


def resolve(world, receipt_id):
    row = hold_resolutions.resolve(world.opened, receipt_id, "capture_time", -30, "2020-02-03T15:04:05", None, NOW + 400)
    world.opened.commit()
    return row.id


def tick(world, at=NOW + 500):
    finish_export.finish_ready(world.opened, world.settings, at, world.tools)
    world.opened.expire_all()


def add_video(world, phone):
    world.original("jo", "immich/2024/IMG_7001.MOV", world.data(phone)[:64] + b"this photo's video")
    world.index_all()


def outcome(world, resolution_id, receipt_id):
    world.opened.expire_all()
    return world.opened.get(ManagedHoldResolution, resolution_id).state, world.opened.get(ManagedImportReceipt, receipt_id).state


class HeldReceiptTests(unittest.TestCase):
    def test_a_held_phone_original_whose_video_is_indexed_before_its_hold_is_resolved_is_never_sent_alone_and_goes_once_it_is_single_again(self):
        for action in ("send_to_immich", "send_new"):
            with self.subTest(action=action):
                world, phone, receipt_id = held_phone(self, action)
                add_video(world, phone)
                before = len(world.uploads())
                resolution_id = resolve(world, receipt_id)
                tick(world)
                self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (0, ("recorded", "prepared")))
                world.opened.execute(delete(MediaItem).where(MediaItem.path == VIDEO))
                world.opened.commit()
                tick(world, NOW + 900)
                self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (1, ("applied", "committed")))

    def test_a_held_phone_original_that_was_transferred_changed_or_lost_its_choice_before_its_hold_is_resolved_is_never_sent(self):
        def changed(world, phone):
            (world.root / phone.path).write_bytes(world.data(phone) + b"edited")
            world.index_all()

        def undone(world, phone):
            world.opened.execute(delete(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_of(world, phone.id).id))

        for label, change in {"transfer": lambda world, phone: record_transfer(world.opened, phone), "changed": changed, "undone": undone}.items():
            with self.subTest(label):
                world, phone, receipt_id = held_phone(self, "send_to_immich")
                change(world, phone)
                world.opened.commit()
                before = len(world.uploads())
                resolution_id = resolve(world, receipt_id)
                tick(world)
                self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (0, ("recorded", "prepared")))

    def test_a_held_photo_sent_without_its_companions_that_gains_a_motion_state_before_its_hold_is_resolved_is_never_sent(self):
        world, item, receipt_id = held_alone(self)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id).values(motion="differs"))
        world.opened.commit()
        resolution_id = resolve(world, receipt_id)
        tick(world)
        self.assertEqual((world.uploads(), outcome(world, resolution_id, receipt_id)), ([], ("recorded", "prepared")))
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id).values(motion=None))
        world.opened.commit()
        tick(world, NOW + 900)
        self.assertEqual((len(world.uploads()), outcome(world, resolution_id, receipt_id)), (1, ("applied", "committed")))

    def test_a_video_backfill_turned_off_or_new_bytes_recorded_after_the_resolution_reads_the_file_stops_the_upload_under_the_lock(self):
        def rechosen(world, phone):
            world.opened.execute(update(MediaItem).where(MediaItem.id == phone.id).values(sha1="e" * 40))
            world.opened.execute(update(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_of(world, phone.id).id).values(sha1="e" * 40))

        changes = {"video": add_video,
                   "off": lambda world, phone: world.opened.execute(update(Person).where(Person.id == phone.person_id).values(managed_backfill="off")),
                   "bytes": rechosen}
        for label, change in changes.items():
            with self.subTest(label):
                world, phone, receipt_id = held_phone(self, "send_to_immich")
                def late(source, receipt, read, world=world, phone=phone, change=change):
                    found = REAL_TAGS(source, receipt, read)
                    change(world, phone)
                    world.opened.commit()
                    return found

                before = len(world.uploads())
                resolution_id = resolve(world, receipt_id)
                with mock.patch.object(hold_apply, "tags_of", late):
                    tick(world)
                self.assertEqual(len(world.uploads()) - before, 0)
                self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).asset_id, None)
                self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "applied")


REFUSED = mock.patch.object(backfill, "gate", return_value=False)


class OneGateTests(unittest.TestCase):
    def test_no_path_uploads_a_backfill_receipt_the_gate_refuses_and_each_uploads_once_it_allows(self):
        world, phone = phone_sent(self, "send_to_immich")
        before = len(world.uploads())
        with REFUSED:
            drained(world)
        receipt = receipt_of(world, phone)
        self.assertEqual((len(world.uploads()) - before, receipt.state, receipt.asset_id), (0, "prepared", None))
        world.opened.add(ManagedSameShotHold(person_id=phone.person_id, owner_id=world.opened.get(Person, phone.person_id).immich_user_id,
                                             receipt_id=receipt.id, found_at=NOW, status="upload", resolved_at=NOW + 1, candidates=json.dumps({"candidates": []})))
        world.opened.commit()

        def send():
            return same_shot_apply.send_one(world.opened, world.settings, world.photos, receipt.id, NOW + 600, world.tools, mock.Mock(side_effect=AssertionError))

        with REFUSED:
            self.assertEqual(send(), "unreadable")
        self.assertEqual(len(world.uploads()) - before, 0)
        self.assertEqual(send(), "sent")
        self.assertEqual(len(world.uploads()) - before, 1)

    def test_a_hold_resolution_uploads_no_backfill_receipt_the_gate_refuses(self):
        for made in (lambda: held_phone(self, "send_to_immich"), lambda: held_alone(self)):
            with self.subTest(made=made):
                world, _item, receipt_id = made()
                before = len(world.uploads())
                resolution_id = resolve(world, receipt_id)
                with REFUSED:
                    tick(world)
                self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (0, ("applied", "prepared")))
                tick(world, NOW + 900)
                self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (1, ("applied", "committed")))

    def test_every_upload_of_a_receipt_starts_from_a_known_caller_and_each_backfill_caller_asks_the_gate_first(self):
        uploads = {"complete_receipt", "complete_live_photo", "receipt_steps", "upload_receipt"}
        found = set()
        gated = {}
        for path in sorted(Path("darkroom").rglob("*.py")):
            tree = ast.parse(path.read_text())
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
                names = [(node.lineno, node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)) for node in calls]
                sending = sorted(line for line, name in names if name in uploads)
                if sending and function.name not in uploads:
                    found.add((path.as_posix(), function.name))
                    gates = [line for line, name in names if name in ("still_sendable", "backfilled", "gate")]
                    gated[(path.as_posix(), function.name)] = bool(gates) and min(gates) < sending[0]
        self.assertEqual(found, {
            ("darkroom/domain/backfill.py", "sent"),
            ("darkroom/domain/backfill.py", "drive_pair"),
            ("darkroom/domain/ingest/hold_apply.py", "send"),
            ("darkroom/domain/managed_ingest.py", "send_one"),
            ("darkroom/domain/managed_ingest.py", "sending"),
            ("darkroom/domain/managed_metadata.py", "live_photo_steps"),
            ("darkroom/domain/transfer_engine.py", "send"),
        })
        self.assertEqual({key for key, first in gated.items() if first}, {("darkroom/domain/backfill.py", "sent"), ("darkroom/domain/ingest/hold_apply.py", "send")})


if __name__ == "__main__":
    unittest.main()
