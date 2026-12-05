import ast
import dataclasses
import json
import unittest
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from sqlalchemy import delete, select, update

from darkroom.domain import backfill, backfill_decisions, hold_resolutions, managed_metadata, run_requests
from darkroom.domain.ingest import finish_export, hold_apply, same_shot_apply
from darkroom.storage.models import Alert, DuplicateRemoval, Export, ImmichAsset, ManagedBackfillDecision, ManagedBackfillItem, Person, ManagedHoldResolution, ManagedImportReceipt, ManagedSameShotHold, MediaItem
from tests.import_world import DAY, NOW
from tests.test_backfill_actions import drained, row_of
from tests.test_backfill import BackfillWorld
from tests.fakes.immich import FakeAsset
from tests.test_backfill_last_actions import state, unrecorded_phone, unusable_phone
from tests.test_backfill_last_safety import REAL_INTEND, STILL as LIVE_STILL, VIDEO as LIVE_VIDEO, expired_pair, held, late, record_transfer, removal_of
from tests.test_managed_hold_apply import NAME, without_time
from tests.test_managed_ingest import OWNER

REAL_TAGS = hold_apply.tags_of
VIDEO = "jo/originals/immich/2024/IMG_7001.MOV"


def receipt_of(world, item):
    world.opened.expire_all()
    return world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{item.id}")).one()


def phone_sent(test, action):
    made = {"send_to_immich": lambda: unrecorded_phone(test, in_immich=False), "send_new": lambda: unusable_phone(test, {"library_id": str(uuid.uuid4())})}
    world, phone = made[action]()
    getattr(backfill_decisions, action)(world.opened, row_of(world, phone.id).id, None, NOW + 200)
    world.opened.commit()
    return world, phone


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


def late_video(world, phone):
    return late(lambda opened, item: opened.add(MediaItem(person_id=item.person_id, source="phone", path=VIDEO, sha1="d" * 40, bytes=5, indexed_at=NOW)))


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

        cases = {"transfer": (lambda world, phone: record_transfer(world.opened, phone), backfill.NOT_OWNED), "changed": (changed, backfill.CHANGED),
                 "undone": (undone, backfill.NOT_CHOSEN)}
        for label, (change, reason) in cases.items():
            with self.subTest(label):
                world, phone, receipt_id = held_phone(self, "send_to_immich")
                change(world, phone)
                world.opened.commit()
                before = len(world.uploads())
                resolution_id = resolve(world, receipt_id)
                tick(world)
                self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (0, ("superseded", "prepared")))
                self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).metadata_hold, "no_instant")
                self.assertEqual(hold_resolutions.due(world.opened), [])
                self.assertEqual(messages(world, resolution_id), [TEXTS[reason]])

    def test_a_phone_send_whose_upload_was_stopped_after_its_receipt_is_sent_by_a_later_run_once_it_qualifies_again(self):
        world, phone = phone_sent(self, "send_to_immich")
        before = len(world.uploads())
        with late_video(world, phone):
            drained(world)
        self.assertEqual((len(world.uploads()) - before, receipt_of(world, phone).asset_id), (0, None))
        world.opened.execute(delete(MediaItem).where(MediaItem.path == VIDEO))
        run_requests.queue(world.opened, run_requests.BACKFILL, row_of(world, phone.id).id, None, NOW + 800)
        world.opened.commit()
        drained(world, NOW + 900)
        self.assertEqual((len(world.uploads()) - before, receipt_of(world, phone).state), (1, "committed"))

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
                ended = label == "bytes"
                self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "superseded" if ended else "applied")
                self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).metadata_hold, "no_instant" if ended else None)


WAITING = "Darkroom has not sent the photo your hold decision is for. {} Your decision stays, and Darkroom tries again."
ENDED = "Darkroom did not send the photo your hold decision was for. {} Your decision is closed and the photo is held again, so you can decide again in Exceptions."
TEXTS = {
    backfill.OFF: WAITING.format("Backfill is turned off for this person."),
    backfill.NOT_OWNED: ENDED.format("The photo is no longer in this person's folder, or it was moved to another person."),
    backfill.NOT_CHOSEN: ENDED.format("The choice to send it no longer stands, or it was made for other bytes of the file."),
    backfill.CHANGED: ENDED.format("The file's bytes changed after it was held."),
    backfill.NOT_SINGLE: WAITING.format("It is no longer a single photo: part of a Live Photo or a motion photo turned up beside it."),
    backfill.NOT_EXPIRED: WAITING.format("Its export can be imported again, and the photo goes with that import."),
    backfill.HELD_TWICE: WAITING.format("Immich holds more than one copy of it now."),
    backfill.IN_IMMICH: ENDED.format("Immich holds a copy of it now."),
    backfill.REMOVING: WAITING.format("Darkroom is removing a copy of it now."),
    backfill.MAY_BE_SENT: ENDED.format("Immich may already hold it from another upload."),
}
TRIED = ("Darkroom stopped sending the photo your hold decision is for after an upload whose outcome is unknown, so Immich may already hold it. {} "
         "Darkroom sends nothing more for it and keeps your decision as it is. Check the photo in Immich.")
UNREADABLE = "Darkroom could not read the photo's copy to apply the hold resolution. It keeps the copy and tries again."


def messages(world, resolution_id):
    world.opened.expire_all()
    return world.opened.scalars(select(Alert.message).where(Alert.key.like(f"managed:resolution-%:{resolution_id}"))).all()


def stored(world, phone, asset_id=None):
    world.opened.add(ImmichAsset(person_id=phone.person_id, asset_id=asset_id or str(uuid.uuid4()), kind="photo", status="stored", sha1=phone.sha1,
                                 original_item_id=phone.id, seen_at=NOW))
    world.opened.commit()


class GateRefusalTests(unittest.TestCase):
    def test_each_refusal_of_the_gate_says_why_ends_the_resolution_only_when_it_cannot_clear_and_a_readable_copy_failure_keeps_its_text(self):
        for reason, text in TEXTS.items():
            with self.subTest(reason=reason):
                world, _phone, receipt_id = held_phone(self, "send_to_immich")
                before = len(world.uploads())
                resolution_id = resolve(world, receipt_id)
                ends = backfill.GATE[reason][1]
                with mock.patch.object(backfill, "refusal", return_value=reason):
                    tick(world)
                    self.assertEqual(messages(world, resolution_id), [text] if ends else [])
                    tick(world, NOW + 2 * DAY)
                self.assertEqual(len(world.uploads()) - before, 0)
                self.assertEqual(messages(world, resolution_id), [text])
                self.assertEqual(outcome(world, resolution_id, receipt_id), ("superseded" if ends else "recorded", "prepared"))
                self.assertEqual(hold_resolutions.due(world.opened), [] if ends else [resolution_id])
        world, phone, receipt_id = held_phone(self, "send_to_immich")
        (world.root / phone.path).write_bytes(world.data(phone) + b"edited")
        resolution_id = resolve(world, receipt_id)
        tick(world, NOW + 2 * DAY)
        self.assertEqual((messages(world, resolution_id), outcome(world, resolution_id, receipt_id)), ([UNREADABLE], ("recorded", "prepared")))

    def test_two_stored_copies_recorded_while_a_send_is_held_stop_it_until_one_or_none_is_left(self):
        for action in ("send_to_immich", "send_new"):
            with self.subTest(action=action):
                world, phone, receipt_id = held_phone(self, action)
                extra = str(uuid.uuid4())
                for asset_id in (extra, None) if action == "send_to_immich" else (extra,):
                    stored(world, phone, asset_id)
                before = len(world.fake.state.assets)
                resolution_id = resolve(world, receipt_id)
                tick(world, NOW + 2 * DAY)
                self.assertEqual((len(world.fake.state.assets) - before, outcome(world, resolution_id, receipt_id)), (0, ("recorded", "prepared")))
                self.assertEqual(messages(world, resolution_id), [TEXTS[backfill.HELD_TWICE]])
                if action == "send_new":
                    world.opened.execute(delete(ImmichAsset).where(ImmichAsset.asset_id == extra))
                    world.opened.commit()
                    tick(world, NOW + 3 * DAY)
                    self.assertEqual((len(world.fake.state.assets) - before, outcome(world, resolution_id, receipt_id)), (1, ("applied", "committed")))

    def test_one_stored_copy_recorded_while_send_it_to_immich_is_held_sends_nothing_and_the_photo_settles_as_a_run_would(self):
        for library, settled in ((None, ("mapped", None)), (str(uuid.uuid4()), ("exception", "unusable"))):
            with self.subTest(library=library):
                world, phone, receipt_id = held_phone(self, "send_to_immich")
                asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(phone), name="IMG_7001.JPG", library_id=library)
                world.fake.add_asset(asset)
                stored(world, phone, asset.id)
                before = len(world.fake.state.assets)
                resolution_id = resolve(world, receipt_id)
                tick(world)
                self.assertEqual((len(world.fake.state.assets) - before, outcome(world, resolution_id, receipt_id)), (0, ("superseded", "prepared")))
                self.assertEqual((messages(world, resolution_id), state(world, phone.id)), ([TEXTS[backfill.IN_IMMICH]], ("exception", "pending")))
                world.backfill(at=NOW + 600)
                self.assertEqual((len(world.fake.state.assets) - before, state(world, phone.id)), (0, settled))

    def test_an_ending_refusal_after_an_upload_whose_outcome_is_unknown_alerts_at_once_restores_nothing_and_immichs_state_never_stops_that_upload(self):
        lost = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets") else None
        for reason in (reason for reason, (_sentence, ends) in backfill.GATE.items() if ends):
            with self.subTest(reason=reason):
                world, _phone, receipt_id = held_phone(self, "send_to_immich")
                resolution_id = resolve(world, receipt_id)
                world.fake.state.intercept = lost
                tick(world)
                world.fake.state.intercept = None
                receipt = world.opened.get(ManagedImportReceipt, receipt_id)
                self.assertEqual((outcome(world, resolution_id, receipt_id), receipt.send_attempts > 0), (("applied", "outcome_unknown"), True))
                sent, before = receipt.expected_metadata, len(world.uploads())
                with mock.patch.object(backfill, "refusal", return_value=reason):
                    tick(world, NOW + 600)
                    if reason in backfill.AFTER_SEND:
                        self.assertEqual((outcome(world, resolution_id, receipt_id), messages(world, resolution_id)), (("applied", "committed"), []))
                        continue
                    self.assertEqual(len(messages(world, resolution_id)), 1)
                    tick(world, NOW + 2 * DAY)
                self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (0, ("applied", "outcome_unknown")))
                self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).expected_metadata, sent)
                self.assertEqual(messages(world, resolution_id), [TRIED.format(backfill.GATE[reason][0][:1].upper() + backfill.GATE[reason][0][1:])])
                self.assertEqual(world.opened.scalars(select(Alert.key).where(Alert.key.like("managed:resolution-%"))).all(), [f"managed:resolution-stopped:{resolution_id}"])

    def test_a_transferred_photo_whose_hold_decision_ends_is_left_as_it_was_and_raises_no_stuck_alert(self):
        world, phone, receipt_id = held_phone(self, "send_to_immich")
        held_row = state(world, phone.id)
        record_transfer(world.opened, phone)
        world.opened.commit()
        resolution_id = resolve(world, receipt_id)
        tick(world)
        self.assertEqual((outcome(world, resolution_id, receipt_id), messages(world, resolution_id)), (("superseded", "prepared"), [TEXTS[backfill.NOT_OWNED]]))
        self.assertEqual(state(world, phone.id), held_row)
        backfill.alert_stuck(world.opened, world.settings, world.opened.get(Person, phone.person_id), NOW + 3 * DAY, None)
        self.assertEqual(world.opened.scalars(select(Alert.key).where(Alert.key.like("managed:backfill:%:stuck:%"))).all(), [])

    def test_a_removal_that_starts_while_a_send_is_held_stops_it_until_the_removal_ends(self):
        world, phone, receipt_id = held_phone(self, "send_to_immich")
        removal_of(world, phone)
        world.opened.commit()
        before = len(world.uploads())
        resolution_id = resolve(world, receipt_id)
        tick(world, NOW + 2 * DAY)
        self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (0, ("recorded", "prepared")))
        self.assertEqual(messages(world, resolution_id), [TEXTS[backfill.REMOVING]])
        world.opened.execute(update(DuplicateRemoval).values(state="refused", reason="the records changed"))
        world.opened.commit()
        tick(world, NOW + 3 * DAY)
        self.assertEqual((len(world.uploads()) - before, outcome(world, resolution_id, receipt_id)), (1, ("applied", "committed")))


REFUSED = mock.patch.object(backfill, "gate", return_value=backfill.NOT_SINGLE)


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


def held_as(hold):
    def intend(*args, **kwargs):
        return dataclasses.replace(REAL_INTEND(*args, **kwargs), hold=hold, taken_utc=None, offset=None, taken_from=None)
    return intend


def borrowed_alone(test, hold="no_instant"):
    world, _export = expired_pair(test)
    still, video = world.google_only_item(LIVE_STILL), world.google_only_item(LIVE_VIDEO)
    video.sidecar_json, video.sidecar_from_still = still.sidecar_json, True
    world.opened.commit()
    backfill_decisions.send_alone(world.opened, row_of(world, video.id).id, None, NOW + 200)
    world.opened.commit()
    with mock.patch.object(managed_metadata, "intend", held_as(hold)):
        drained(world)
    receipt = receipt_of(world, video)
    test.assertEqual((receipt.state, receipt.metadata_hold), ("prepared", hold))
    return world, video, receipt.id


def intended(world, receipt_id):
    world.opened.expire_all()
    return managed_metadata.intended_of(world.opened.get(ManagedImportReceipt, receipt_id).expected_metadata)


STILL_TIME = 1_500_000_000.0


def by_owner(world, receipt_id):
    row = hold_resolutions.resolve(world.opened, receipt_id, "capture_time", -240, "2017-07-14T02:40:00", None, NOW + 400)
    world.opened.commit()
    return row.id


class BorrowedSidecarTests(unittest.TestCase):
    def test_a_video_sent_without_its_companions_with_the_stills_sidecar_takes_the_owners_capture_time_and_is_sent(self):
        world, _video, receipt_id = borrowed_alone(self)
        resolution_id = by_owner(world, receipt_id)
        tick(world)
        found = intended(world, receipt_id)
        self.assertEqual((outcome(world, resolution_id, receipt_id), len(world.uploads())), (("applied", "committed"), 1))
        self.assertEqual((found.taken_from, found.taken_utc, found.offset), ("owner", datetime(2017, 7, 14, 6, 40, 0, tzinfo=UTC).timestamp(), -240))

    def test_its_hold_resolution_reads_the_borrowed_sidecar_as_the_run_did_filling_gaps_and_correcting_nothing(self):
        world, _video, receipt_id = borrowed_alone(self, "unknown_offset")
        planned = []

        def watched(*args, **kwargs):
            planned.append(kwargs.get("corrects"))
            return REAL_INTEND(*args, **kwargs)
        row = hold_resolutions.resolve(world.opened, receipt_id, "offset", -240, None, None, NOW + 400)
        world.opened.commit()
        with mock.patch.object(managed_metadata, "intend", watched):
            tick(world)
        found = intended(world, receipt_id)
        self.assertEqual((planned[:1], found.taken_from, found.taken_utc, found.offset), ([False], "owner", STILL_TIME, -240))
        self.assertEqual((outcome(world, row.id, receipt_id), len(world.uploads())), (("applied", "committed"), 1))

    def test_a_video_with_the_stills_sidecar_not_chosen_to_go_alone_keeps_the_guard(self):
        world, video, receipt_id = borrowed_alone(self)
        world.opened.execute(delete(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_of(world, video.id).id))
        world.opened.commit()
        resolution_id = by_owner(world, receipt_id)
        tick(world, NOW + 2 * DAY)
        self.assertEqual((outcome(world, resolution_id, receipt_id), world.uploads(), messages(world, resolution_id)), (("recorded", "prepared"), [], [UNREADABLE]))


def refused_as(reason):
    return mock.patch.object(backfill, "refusal", return_value=reason)


def kinds(world, resolution_id):
    world.opened.expire_all()
    return world.opened.execute(select(Alert.key, Alert.closed.is_not(None)).where(Alert.key.like(f"managed:resolution-%:{resolution_id}")).order_by(Alert.id)).all()


class AlertSequenceTests(unittest.TestCase):
    def waiting(self, reason):
        world, _phone, receipt_id = held_phone(self, "send_to_immich")
        resolution_id = resolve(world, receipt_id)
        with refused_as(reason):
            tick(world)
            tick(world, NOW + 2 * DAY)
        self.assertEqual(messages(world, resolution_id), [TEXTS[reason]])
        return world, receipt_id, resolution_id

    def test_a_decision_that_waits_for_a_day_then_ends_says_it_ended(self):
        world, receipt_id, resolution_id = self.waiting(backfill.HELD_TWICE)
        with refused_as(backfill.IN_IMMICH):
            tick(world, NOW + 3 * DAY)
        self.assertEqual(outcome(world, resolution_id, receipt_id), ("superseded", "prepared"))
        self.assertEqual(messages(world, resolution_id), [TEXTS[backfill.HELD_TWICE], TEXTS[backfill.IN_IMMICH]])
        self.assertEqual(kinds(world, resolution_id), [(f"managed:resolution-refused:{resolution_id}", True), (f"managed:resolution-ended:{resolution_id}", True)])

    def test_a_decision_that_waits_for_a_day_then_stops_after_an_unknown_upload_says_it_stopped(self):
        world, _phone, receipt_id = held_phone(self, "send_to_immich")
        resolution_id = resolve(world, receipt_id)
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets") else None
        tick(world)
        world.fake.state.intercept = None
        with refused_as(backfill.NOT_SINGLE):
            tick(world, NOW + 600)
            tick(world, NOW + 2 * DAY)
        with refused_as(backfill.NOT_CHOSEN):
            tick(world, NOW + 3 * DAY)
        self.assertEqual(outcome(world, resolution_id, receipt_id), ("applied", "outcome_unknown"))
        self.assertEqual(messages(world, resolution_id), [TEXTS[backfill.NOT_SINGLE],
                                                          TRIED.format("The choice to send it no longer stands, or it was made for other bytes of the file.")])
        self.assertEqual([key for key, _closed in kinds(world, resolution_id)], [f"managed:resolution-refused:{resolution_id}", f"managed:resolution-stopped:{resolution_id}"])

    def test_a_decision_that_waits_for_a_day_then_is_sent_raises_nothing_more_and_leaves_no_alert_open(self):
        world, receipt_id, resolution_id = self.waiting(backfill.NOT_SINGLE)
        tick(world, NOW + 3 * DAY)
        self.assertEqual((outcome(world, resolution_id, receipt_id), messages(world, resolution_id)), (("applied", "committed"), [TEXTS[backfill.NOT_SINGLE]]))
        self.assertEqual(kinds(world, resolution_id), [(f"managed:resolution-refused:{resolution_id}", True)])
