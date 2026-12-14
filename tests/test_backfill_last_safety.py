import contextlib
import dataclasses
import os
from pathlib import PurePosixPath
import unittest
import uuid
from unittest import mock

from sqlalchemy import delete, event, insert, select, update

from darkroom.domain.ingest import hold_apply
from darkroom.domain import backfill, backfill_decisions, exceptions, managed_metadata, pixel_source, retention_gate, run_requests, takeout_copies, third_copies
from darkroom.storage import paths
from darkroom.storage.models import (DedupeDecision, ImmichAsset, ManagedAssetOrigin, ManagedAssetVersion, ManagedPixelSource, DuplicateRemoval, Export, ExportPart, ManagedBackfillDecision, ManagedBackfillItem, ManagedImportIntent,
                                     ManagedImportReceipt, MediaItem, Person, PixelCopy, RunRequest, TakeoutEntry, ThirdCopyRemoval, Transfer, TransferItem)
from tests.standing_rules import asking
from tests.import_world import NOW
from tests.test_backfill import MOMENT, PHONE, BackfillWorld, live_only
from tests.test_backfill_actions import PHOTO, drained, row_of
from tests.test_backfill_last_actions import counted, events_of, refused_pixels, state, unfinished_photo, unknown_account, unrecorded_phone, unusable_phone
from tests.test_run_now import request_of, result_of, runner

STILL, VIDEO = "IMG_3001.HEIC", "IMG_3001.MOV"
ACTIONS = ("send_new", "send_to_immich", "source_account", "off_pixels", "retry_pixels", "send_alone")
HISTORIES = ("none", "send_as_is", "capture_time", "safe_name", "leave_out", "companion", "split", "half_alone", "accept_parts", "new_live", "send_alone",
             "partner_companion", "partner_split", "partner_half_alone", "partner_send_alone", "running", "partner_running", "copied", "removing", "kept_removing",
             "removal_refused", "third_copy", "partner_removing", "every_last_choice", "every_last_choice_other_bytes", "stored_twice", "video_beside")
SLICE_14 = {"send_as_is": {"prior_sha1": "0" * 40, "prior_bytes": 5, "sha1": "1" * 40, "bytes": 5}, "capture_time": {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"},
            "safe_name": {"upload_name": "photo.jpg"}, "leave_out": {"undone_at": NOW + 150}}
GATED = ("send_new", "send_to_immich", "send_alone")
WORLD = (backfill.REMOVING, backfill.NOT_EXPIRED, backfill.NOT_SINGLE, backfill.HELD_TWICE, backfill.IN_IMMICH, backfill.MAY_BE_SENT)
WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def expired_pair(test):
    world, export = BackfillWorld.ran(test, live_only, 1)
    world.opened.execute(update(Export).where(Export.id == export.id).values(status="expired"))
    world.opened.commit()
    world.backfill()
    test.assertEqual(world.report(), {"export_unfinished": [STILL, VIDEO]})
    return world, export


def decided_on(world, row_number, action, **values):
    row = world.opened.get(ManagedBackfillItem, row_number)
    if action in ACTIONS:
        item = world.opened.get(MediaItem, row.item_id)
        values = {"sha1": item.sha1, "bytes": item.bytes} | values
    world.opened.add(ManagedBackfillDecision(backfill_item_id=row_number, action=action, prior_reason=row.reason or "missing", prior_since=row.since,
                                             decided_at=NOW + (80 if action == "leave_out" else 100), **values))


def may_be_sent(world, item):
    intent = world.opened.scalars(select(ManagedImportIntent).where(ManagedImportIntent.person_id == item.person_id, ManagedImportIntent.kind == backfill.KIND)
                                  .order_by(ManagedImportIntent.id)).first()
    if intent is None:
        intent = ManagedImportIntent(person_id=item.person_id, kind=backfill.KIND, owner_id="copied-owner", resource_manifest=backfill.MANIFEST, created_at=NOW)
        world.opened.add(intent)
        world.opened.flush()
    world.opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=f"{backfill.KEY}{item.id}", compound_key=f"{backfill.KEY}{item.id}", source_sha1=item.sha1,
                                          expected_bytes=item.bytes, expected_metadata="{}", updated_at=NOW))


def removal_of(world, item, kept=False, state="pending"):
    other = "jo/originals/immich/elsewhere.jpg" if item.source == "takeout" else "jo/google-only/elsewhere.jpg"
    ends = {"kept_item_id": item.id, "kept_path": item.path, "kept_sha1": item.sha1, "removed_item_id": None, "removed_path": other, "removed_sha1": "2" * 40} if kept else {
        "kept_item_id": None, "kept_path": other, "kept_sha1": "1" * 40, "removed_item_id": item.id, "removed_path": item.path, "removed_sha1": item.sha1}
    world.opened.add(DuplicateRemoval(person_id=item.person_id, **ends, removed_source="phone" if (item.source == "phone") != kept else "takeout",
                                      rule="takeout_better" if (item.source == "phone") != kept else "phone_better", tier=2, state=state,
                                      reason="the records changed" if state == "refused" else None, created_at=NOW))


def third_copy(world, item):
    world.opened.add(ThirdCopyRemoval(person_id=item.person_id, item_id=item.id, group_key=f"group-{item.id}", path=item.path, sha1=item.sha1, bytes=item.bytes,
                                      owner_id="copied-owner", asset_id=str(uuid.uuid4()), immich_evidence="{}", google_tier=1, google_evidence="{}",
                                      state="pending", created_at=NOW))


def earlier(world, history, target, partner):
    mine, item = target, world.opened.get(MediaItem, world.opened.get(ManagedBackfillItem, target).item_id)
    if history in SLICE_14:
        decided_on(world, mine, history, **SLICE_14[history])
    elif history == "companion" and partner is not None:
        decided_on(world, mine, "companion", companion_id=partner)
        decided_on(world, partner, "companion", companion_id=mine)
    elif history in ("split", "half_alone", "accept_parts", "new_live", "send_alone"):
        decided_on(world, mine, history)
    elif history == "partner_companion" and partner is not None:
        decided_on(world, partner, "companion", companion_id=mine)
    elif history.startswith("partner_") and history.removeprefix("partner_") in ("split", "half_alone", "send_alone") and partner is not None:
        decided_on(world, partner, history.removeprefix("partner_"))
    elif history == "running":
        run_requests.queue(world.opened, run_requests.BACKFILL, mine, None, NOW + 200)
    elif history == "partner_running" and partner is not None:
        run_requests.queue(world.opened, run_requests.BACKFILL, partner, None, NOW + 200)
    elif history == "copied":
        may_be_sent(world, item)
    elif history in ("removing", "kept_removing", "removal_refused"):
        removal_of(world, item, kept=history == "kept_removing", state="refused" if history == "removal_refused" else "pending")
    elif history == "third_copy":
        third_copy(world, item)
    elif history in ("every_last_choice", "every_last_choice_other_bytes"):
        for action in ACTIONS:
            decided_on(world, mine, action, **({"account_id": world.account} if action == "source_account" else {}),
                       **({"sha1": "0" * 40} if history.endswith("other_bytes") else {}))
    elif history == "video_beside":
        beside = PurePosixPath(item.path).with_suffix(".MOV")
        world.opened.add(MediaItem(person_id=item.person_id, source=item.source, path=str(beside), sha1="d" * 40, bytes=5, indexed_at=NOW))
    elif history == "stored_twice":
        for _ in range(2):
            world.opened.add(ImmichAsset(person_id=item.person_id, asset_id=str(uuid.uuid4()), kind="photo", status="stored", sha1=item.sha1,
                                         original_item_id=item.id, seen_at=NOW))
    elif history == "partner_removing" and partner is not None:
        removal_of(world, world.opened.get(MediaItem, world.opened.get(ManagedBackfillItem, partner).item_id))
    world.opened.commit()


def forgotten(world, receipts, intents, removals, assets, items):
    world.opened.rollback()
    for table in (ManagedBackfillDecision, RunRequest, ThirdCopyRemoval):
        world.opened.execute(delete(table))
    world.opened.execute(delete(DuplicateRemoval).where(DuplicateRemoval.id.not_in(removals)))
    world.opened.execute(delete(ImmichAsset).where(ImmichAsset.id.not_in(assets)))
    world.opened.execute(delete(MediaItem).where(MediaItem.id.not_in(items)))
    world.opened.execute(delete(ManagedImportReceipt).where(ManagedImportReceipt.id.not_in(receipts)))
    world.opened.execute(delete(ManagedImportIntent).where(ManagedImportIntent.id.not_in(intents)))
    world.opened.commit()


def routes(world, account):
    return {"send_new": lambda row: exceptions.send_new(world.opened, row, None, NOW + 300),
            "send_to_immich": lambda row: exceptions.send_to_immich(world.opened, row, None, NOW + 300),
            "source_account": lambda row: exceptions.source_account(world.opened, row, account, None, NOW + 300),
            "off_pixels": lambda row: exceptions.off_pixels(world.opened, row, None, NOW + 300),
            "retry_pixels": lambda row: exceptions.retry_pixels(world.opened, row, None, NOW + 300),
            "send_alone": lambda row: exceptions.send_alone(world.opened, row, None, NOW + 300)}


def answers(world, target):
    world.opened.expire_all()
    listed = exceptions.backfill_rows(world.opened, [target], NOW + 300)[target]["actions"]
    detail = exceptions.backfill_detail(world.opened, target, NOW + 300)["actions"]
    world.opened.rollback()
    accepted = {}
    for action, choose in routes(world, world.account).items():
        try:
            choose(target)
            accepted[action] = True
        except (backfill_decisions.Conflict, exceptions.NoSuchException):
            accepted[action] = False
        world.opened.rollback()
    return listed, detail, accepted


def statements(world, ask):
    seen = []

    def count(*_args):
        seen.append(1)

    bind = world.opened.get_bind()
    event.listen(bind, "before_cursor_execute", count)
    try:
        found = ask()
    finally:
        event.remove(bind, "before_cursor_execute", count)
    return found, len(seen)


def facts(world, item_id):
    world.opened.expire_all()
    item = world.opened.get(MediaItem, item_id)
    decisions = world.opened.execute(select(DedupeDecision.id, DedupeDecision.matched_item_id, DedupeDecision.tier, DedupeDecision.reversed_at)
                                     .where((DedupeDecision.takeout_item_id == item_id) | (DedupeDecision.matched_item_id == item_id)).order_by(DedupeDecision.id)).all()
    copies = world.opened.execute(select(PixelCopy.id, PixelCopy.state, PixelCopy.sha1, PixelCopy.bytes, PixelCopy.placed_at, PixelCopy.pruned_at)
                                  .where(PixelCopy.item_id == item_id).order_by(PixelCopy.id)).all()
    return ((item.path, item.sha1, item.bytes, item.phash, item.width, item.height, item.captured_utc, item.captured_local, item.make, item.model, item.source),
            decisions, copies)


def originals(world):
    found = {}
    top = world.root / "jo" / "originals"
    for path in sorted([top, *top.rglob("*")]):
        seen = path.lstat()
        found[str(path.relative_to(world.root))] = (seen.st_ino, seen.st_size, seen.st_mtime_ns, seen.st_mode)
    return found


class Opened:
    def __init__(self, root):
        self.root, self.written = str(root), []

    def __enter__(self):
        real = os.open

        def watched(path, flags, *args, **kwargs):
            fd = real(path, flags, *args, **kwargs)
            if flags & WRITING:
                self.written.append(os.readlink(f"/proc/self/fd/{fd}"))
            return fd

        self.patched = mock.patch("os.open", watched)
        self.patched.start()
        return self

    def __exit__(self, *_exc):
        self.patched.stop()

    def originals(self):
        return [path for path in self.written if path.startswith(f"{self.root}/jo/originals")]


def other_row(world, item_id):
    return world.opened.scalars(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id != item_id).order_by(ManagedBackfillItem.id)).first()


class AgreementTests(unittest.TestCase):
    def table(self, world, item_id, partner=None):
        world.opened.expire_all()
        target = row_of(world, item_id).id
        receipts = set(world.opened.scalars(select(ManagedImportReceipt.id)))
        intents = set(world.opened.scalars(select(ManagedImportIntent.id)))
        removals = set(world.opened.scalars(select(DuplicateRemoval.id)))
        assets = set(world.opened.scalars(select(ImmichAsset.id)))
        items = set(world.opened.scalars(select(MediaItem.id)))
        found = {}
        for history in HISTORIES:
            with self.subTest(item=item_id, history=history):
                earlier(world, history, target, partner)
                self.gate_agrees(world, target)
                listed, detail, accepted = answers(world, target)
                for action in ACTIONS:
                    self.assertEqual((action in listed, action in detail), (accepted[action], accepted[action]), action)
                found[history] = [action for action in ACTIONS if accepted[action]]
            forgotten(world, receipts, intents, removals, assets, items)
        return found

    def gate_agrees(self, world, target):
        world.opened.expire_all()
        row = world.opened.get(ManagedBackfillItem, target)
        item, person = world.opened.get(MediaItem, row.item_id), world.opened.get(Person, row.person_id)
        found = backfill_decisions.more_of(world.opened, [target]).get(target)
        for action, refused in ({} if found is None else found.refusals).items():
            if action not in GATED or refused == backfill_decisions.NOT_MORE:
                continue
            decided_on(world, target, action)
            world.opened.commit()
            with self.subTest(gate=action, refused=refused):
                self.assertIn(refused, (*WORLD, None, backfill_decisions.CHOSEN, backfill_decisions.RUNNING))
                self.assertEqual(backfill.refusal(world.opened, person, item), refused if refused in WORLD else None)
            world.opened.execute(delete(ManagedBackfillDecision).where(ManagedBackfillDecision.id == max(world.opened.scalars(select(ManagedBackfillDecision.id)))))
            world.opened.commit()

    def expect(self, found, offered, kept):
        withheld = ("running", "copied", "removing", "kept_removing", "third_copy", "every_last_choice")
        for history, actions in found.items():
            with self.subTest(history=history):
                wanted = kept.get(history, [] if history in withheld else offered)
                self.assertEqual(actions, wanted)

    def test_where_a_last_choice_is_offered_after_earlier_decisions_list_detail_and_route_agree(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        self.expect(self.table(world, phone.id), ["send_new"], {"video_beside": [], "stored_twice": []})
        world, phone = unrecorded_phone(self, in_immich=False)
        self.expect(self.table(world, phone.id, other_row(world, phone.id)), ["send_to_immich"], {"stored_twice": [], "video_beside": []})
        world, item = unknown_account(self)
        self.expect(self.table(world, item.id, other_row(world, item.id)), ["source_account", "off_pixels"],
                    {"copied": ["source_account", "off_pixels"]})
        world, phone, removal = refused_pixels(self)
        removal.state, removal.reason = "refused", "the records changed"
        world.opened.commit()
        self.expect(self.table(world, phone.id, other_row(world, phone.id)), ["retry_pixels"], {"copied": ["retry_pixels"]})
        world, _export = expired_pair(self)
        still, video = world.google_only_item(STILL), world.google_only_item(VIDEO)
        self.expect(self.table(world, still.id, row_of(world, video.id).id), ["send_alone"], {"send_alone": []})


class RemovalInProgressTests(unittest.TestCase):
    def cases(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        yield world, phone, "send_new"
        world, phone = unrecorded_phone(self, in_immich=False)
        yield world, phone, "send_to_immich"
        world, item = unknown_account(self)
        yield world, item, "source_account"
        world, item = unknown_account(self)
        yield world, item, "off_pixels"
        world, phone, removal = refused_pixels(self)
        removal.state, removal.reason = "refused", "the records changed"
        world.opened.commit()
        yield world, phone, "retry_pixels"
        world, item, _export = unfinished_photo(self, "expired")
        yield world, item, "send_alone"

    def test_no_last_choice_is_offered_or_taken_while_a_copy_of_the_photo_is_being_removed_and_a_refused_removal_holds_nothing(self):
        for world, item, action in self.cases():
            row_id = row_of(world, item.id).id
            for kept in (False, True):
                with self.subTest(action=action, kept=kept):
                    removal_of(world, item, kept=kept)
                    world.opened.commit()
                    self.assertNotIn(action, backfill_decisions.more_offers(world.opened, row_id))
                    self.assertNotIn(action, exceptions.backfill_detail(world.opened, row_id, NOW + 200)["actions"])
                    with self.assertRaisesRegex(backfill_decisions.Conflict, "removing a copy of this photo"):
                        routes(world, world.account)[action](row_id)
                    world.opened.rollback()
                    self.assertEqual((counted(world, ManagedBackfillDecision), counted(world, RunRequest), events_of(world)), (0, 0, []))
                    world.opened.execute(update(DuplicateRemoval).where(DuplicateRemoval.state == "pending").values(state="refused", reason="the records changed"))
                    world.opened.commit()
                    self.assertIn(action, backfill_decisions.more_offers(world.opened, row_id))

    def test_a_removal_found_before_the_choice_refuses_it_under_the_lock_and_once_it_removes_the_copy_nothing_is_left_to_send(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        row_id = row_of(world, phone.id).id
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["send_to_immich"])
        removal_of(world, phone)
        world.opened.commit()
        uploads = len(world.uploads())
        with self.assertRaisesRegex(backfill_decisions.Conflict, "removing a copy of this photo"):
            backfill_decisions.send_to_immich(world.opened, row_id, None, NOW + 200)
        world.opened.rollback()
        world.opened.execute(update(DuplicateRemoval).values(state="removed", removed_at=NOW + 250))
        world.opened.delete(world.opened.get(MediaItem, phone.id))
        world.opened.commit()
        with self.assertRaises(backfill_decisions.NoSuchItem):
            backfill_decisions.send_to_immich(world.opened, row_id, None, NOW + 300)
        world.opened.rollback()
        with asking():
            drained(world)
        self.assertEqual((counted(world, ManagedBackfillDecision), counted(world, RunRequest), len(world.uploads())), (0, 0, uploads))


class QueryCountTests(unittest.TestCase):
    def test_the_list_asks_the_same_number_of_questions_however_many_rows_it_shows(self):
        world, phone, removal = refused_pixels(self)
        removal.state, removal.reason = "refused", "the records changed"
        world.opened.commit()
        more = row_of(world, world.google_only_item(PHOTO).id)
        more.reason = "no_source_account"
        world.opened.commit()
        rows = [row_of(world, phone.id).id, row_of(world, world.google_only_item("IMG_5003.JPG").id).id, more.id]
        world.opened.expire_all()
        two, asked_two = statements(world, lambda: backfill_decisions.more_offers_of(world.opened, rows[:2]))
        world.opened.expire_all()
        every, asked_all = statements(world, lambda: backfill_decisions.more_offers_of(world.opened, rows))
        self.assertEqual(two, {rows[0]: ["retry_pixels", "check_again"], rows[1]: ["source_account", "off_pixels"]})
        self.assertEqual(every, two | {rows[2]: ["source_account", "off_pixels"]})
        self.assertEqual(asked_two, asked_all)
        world.opened.expire_all()
        _rows, listed_two = statements(world, lambda: exceptions.backfill_rows(world.opened, rows[:2], NOW + 300))
        world.opened.expire_all()
        _rows, listed_all = statements(world, lambda: exceptions.backfill_rows(world.opened, rows, NOW + 300))
        self.assertEqual(listed_two, listed_all)


class AloneChoiceTests(unittest.TestCase):
    def test_a_half_sent_without_its_companions_is_never_sent_in_a_pair_and_its_other_half_stays_offered_when_that_half_runs_first(self):
        world, export = expired_pair(self)
        still, video = world.google_only_item(STILL), world.google_only_item(VIDEO)
        still_row, video_row = row_of(world, still.id).id, row_of(world, video.id).id
        self.assertEqual(backfill_decisions.more_offers_of(world.opened, [still_row, video_row]), {still_row: ["send_alone"], video_row: ["send_alone"]})
        first, _created = run_requests.queue(world.opened, run_requests.BACKFILL, video_row, None, NOW + 190)
        world.opened.commit()
        _decision, run = backfill_decisions.send_alone(world.opened, still_row, None, NOW + 200)
        world.opened.commit()
        self.assertLess(first.id, run.id)
        drained(world)
        self.assertEqual((state(world, still.id), state(world, video.id)), (("mapped", None), ("exception", "export_unfinished")))
        self.assertEqual([(asset.name, asset.live_video_id) for asset in world.fake.state.assets], [(STILL, None)])
        self.assertEqual(exceptions.backfill_rows(world.opened, [video_row], NOW + 400)[video_row]["actions"], ["send_alone"])
        self.assertEqual(exceptions.backfill_detail(world.opened, video_row, NOW + 400)["actions"], ["send_alone"])
        self.assertEqual(world.opened.get(Export, export.id).status, "expired")

    def test_a_half_sent_without_its_companions_is_not_taken_into_a_pair_when_its_other_half_runs_after_it(self):
        world, _export = expired_pair(self)
        still, video = world.google_only_item(STILL), world.google_only_item(VIDEO)
        backfill_decisions.send_alone(world.opened, row_of(world, still.id).id, None, NOW + 200)
        world.opened.commit()
        drained(world)
        video_row = row_of(world, video.id).id
        run_requests.queue(world.opened, run_requests.BACKFILL, video_row, None, NOW + 400)
        world.opened.commit()
        drained(world, NOW + 500)
        self.assertEqual((state(world, still.id), state(world, video.id)), (("mapped", None), ("exception", "export_unfinished")))
        self.assertEqual([(asset.name, asset.live_video_id) for asset in world.fake.state.assets], [(STILL, None)])
        self.assertEqual(backfill_decisions.more_offers(world.opened, video_row), ["send_alone"])


class DeletionSafetyTests(unittest.TestCase):
    def cases(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        yield world, phone, lambda row: backfill_decisions.send_new(world.opened, row, None, NOW + 200)
        world, phone = unusable_phone(self, {"offline": True})
        yield world, phone, lambda row: backfill_decisions.send_new(world.opened, row, None, NOW + 200)
        world, phone = unrecorded_phone(self, in_immich=False)
        yield world, phone, lambda row: backfill_decisions.send_to_immich(world.opened, row, None, NOW + 200)
        world, phone = unrecorded_phone(self, in_immich=True)
        yield world, phone, lambda row: backfill_decisions.send_to_immich(world.opened, row, None, NOW + 200)
        world, item = unknown_account(self)
        yield world, item, lambda row: backfill_decisions.source_account(world.opened, row, world.account, None, NOW + 200)
        world, item = unknown_account(self)
        yield world, item, lambda row: backfill_decisions.off_pixels(world.opened, row, None, NOW + 200)
        world, phone, removal = refused_pixels(self)
        removal.state, removal.reason = "refused", "the records changed"
        world.opened.commit()
        yield world, phone, lambda row: backfill_decisions.retry_pixels(world.opened, row, None, NOW + 200)
        world, item, _export = unfinished_photo(self, "expired")
        yield world, item, lambda row: backfill_decisions.send_alone(world.opened, row, None, NOW + 200)

    def test_no_choice_changes_a_fact_a_remover_decides_on_and_nothing_under_originals_is_written(self):
        for world, item, choose in self.cases():
            with self.subTest(item=item.path):
                row_id = row_of(world, item.id).id
                before, files, library = facts(world, item.id), originals(world), world.library()
                person = world.opened.get(Person, item.person_id)
                paired = [(pair.takeout.id, pair.phone.id) for pair in takeout_copies.pairs(world.opened, person)]
                with Opened(world.root) as opened:
                    choose(row_id)
                    world.opened.commit()
                    drained(world)
                self.assertEqual(opened.originals(), [])
                self.assertEqual((facts(world, item.id)[:2], originals(world), world.library()), (before[:2], files, library))
                self.assertEqual([copy[1:4] for copy in facts(world, item.id)[2]], [copy[1:4] for copy in before[2]])
                world.opened.expire_all()
                person = world.opened.get(Person, item.person_id)
                self.assertEqual([(pair.takeout.id, pair.phone.id) for pair in takeout_copies.pairs(world.opened, person)], paired)

    def test_a_photo_sent_is_mapped_only_to_a_version_with_its_own_checksum_and_size(self):
        for world, item, choose in self.cases():
            with self.subTest(item=item.path):
                choose(row_of(world, item.id).id)
                world.opened.commit()
                drained(world)
                world.opened.expire_all()
                person, current = world.opened.get(Person, item.person_id), world.opened.get(MediaItem, item.id)
                try:
                    version = third_copies.mapped_version(world.opened, person, current)
                except third_copies.Refused:
                    continue
                self.assertEqual((version.sha1, version.bytes), (current.sha1, current.bytes))

    def test_a_photo_sent_without_its_companions_frees_no_part_and_no_held_copy_of_its_export(self):
        world, item, export = unfinished_photo(self, "expired")
        backfill_decisions.send_alone(world.opened, row_of(world, item.id).id, None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual(state(world, item.id), ("mapped", None))
        world.opened.expire_all()
        units = [*world.opened.scalars(select(ExportPart).where(ExportPart.export_id == export.id)),
                 *world.opened.scalars(select(TakeoutEntry).where(TakeoutEntry.export_id == export.id))]
        self.assertTrue(units)
        for unit in units:
            with self.subTest(unit=type(unit).__name__):
                self.assertIsNotNone(retention_gate.refusal(world.opened, unit))
        self.assertNotIn(export.id, retention_gate.waiting_exports(world.opened))

    def test_the_backfill_reads_a_phone_original_read_only_and_only_from_the_folders_it_names(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        with paths.open_library_file(world.photos, "jo", phone.path, paths.BACKFILL_FOLDERS) as handle:
            self.assertEqual(handle.read(), world.data(phone))
            with self.assertRaises(OSError):
                handle.write(b"x")
        with self.assertRaises((paths.OutsideRoot, ValueError, OSError)):
            paths.open_library_file(world.photos, "jo", phone.path)
        with self.assertRaises((paths.OutsideRoot, ValueError, OSError)):
            paths.open_library_file(world.photos, "jo", "jo/originals/other/IMG_7001.JPG", paths.BACKFILL_FOLDERS)


class RunLineTests(unittest.TestCase):
    def line(self, world, run):
        world.opened.commit()
        drained(world)
        return request_of(world.opened, run.id), result_of(world.opened, run.id)

    def test_each_choice_that_sends_or_moves_copies_says_immich_holds_it_now(self):
        done = (("done", "backfill", "done"), "Backfill: Immich holds it now.")
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        self.assertEqual(self.line(world, backfill_decisions.send_new(world.opened, row_of(world, phone.id).id, None, NOW + 200)[1]), done)
        world, phone = unrecorded_phone(self, in_immich=False)
        self.assertEqual(self.line(world, backfill_decisions.send_to_immich(world.opened, row_of(world, phone.id).id, None, NOW + 200)[1]), done)
        world, item = unknown_account(self)
        self.assertEqual(self.line(world, backfill_decisions.source_account(world.opened, row_of(world, item.id).id, world.account, None, NOW + 200)[1]), done)
        world, item, _export = unfinished_photo(self, "expired")
        self.assertEqual(self.line(world, backfill_decisions.send_alone(world.opened, row_of(world, item.id).id, None, NOW + 200)[1]), done)
        world, phone, removal = refused_pixels(self)
        removal.state, removal.reason = "refused", "the records changed"
        world.opened.commit()
        self.assertEqual(self.line(world, backfill_decisions.retry_pixels(world.opened, row_of(world, phone.id).id, None, NOW + 200)[1]), done)

    def test_a_choice_whose_run_leaves_the_photo_needing_you_says_so(self):
        world, phone, _removal = refused_pixels(self)
        row_id = row_of(world, phone.id).id
        world.opened.execute(update(DuplicateRemoval).values(state="refused", reason="the records changed"))
        world.opened.commit()
        _decision, run = backfill_decisions.retry_pixels(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        with mock.patch.object(backfill, "pixels", return_value="pixel_refused"):
            self.assertEqual(self.line(world, run), (("done", "backfill", "unchanged"), "Backfill: tried again; it still needs a look."))
        world, phone = unusable_phone(self, {"offline": True})
        self.assertEqual(self.line(world, backfill_decisions.send_new(world.opened, row_of(world, phone.id).id, None, NOW + 200)[1]),
                         (("done", "backfill", "unchanged"), "Backfill: tried again; it still needs a look."))

    def test_a_choice_whose_run_could_not_start_says_why_and_offers_check_again(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        row_id = row_of(world, phone.id).id
        _decision, run = backfill_decisions.send_to_immich(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        runner(world, at=NOW + 300, share_problem=lambda opened: "moved").drain(world.opened)
        self.assertEqual(result_of(world.opened, run.id), "Backfill: the share check failed, so nothing was tried.")
        self.assertEqual(exceptions.backfill_detail(world.opened, row_id, NOW + 310)["actions"], ["check_again"])
        world, item, _export = unfinished_photo(self, "expired")
        row_id = row_of(world, item.id).id
        _decision, run = backfill_decisions.send_alone(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        with mock.patch.object(backfill, "run_item", side_effect=OSError("disk")):
            runner(world, at=NOW + 300).drain(world.opened)
        self.assertEqual(result_of(world.opened, run.id), "Backfill: Immich could not be reached; Darkroom tries again on the next backfill run.")
        self.assertEqual(exceptions.backfill_detail(world.opened, row_id, NOW + 310)["actions"], ["check_again"])


class GuardTests(unittest.TestCase):
    def test_a_photo_that_may_already_be_in_immich_is_offered_no_send_and_refused_one(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        row_id = row_of(world, phone.id).id
        may_be_sent(world, phone)
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "may already be in Immich"):
            backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)

    def test_a_photo_with_a_motion_state_or_outside_its_folder_is_offered_no_send(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        row_id = row_of(world, phone.id).id
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(motion="differs"))
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "single photo"):
            backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)
        world.opened.rollback()
        world, item, _export = unfinished_photo(self, "expired")
        row_id = row_of(world, item.id).id
        for change in ({"motion": "differs"},):
            world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(**change))
            world.opened.commit()
            self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
            with self.assertRaisesRegex(backfill_decisions.Conflict, "single photo"):
                backfill_decisions.send_alone(world.opened, row_id, None, NOW + 200)
            world.opened.rollback()
            world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(motion=None))
        world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(path=f"jo/elsewhere/{PHOTO}"))
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "single photo"):
            backfill_decisions.send_alone(world.opened, row_id, None, NOW + 200)

    def test_a_takeout_copy_that_is_half_of_a_live_photo_is_offered_no_new_copy(self):
        world, _export = expired_pair(self)
        still = world.google_only_item(STILL)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id).values(reason="unusable"))
        world.opened.commit()
        row_id = row_of(world, still.id).id
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "single photo"):
            backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)

    def test_a_person_with_no_google_account_is_offered_no_account_choice_and_refused_one(self):
        world, item = unknown_account(self)
        row_id = row_of(world, item.id).id
        with mock.patch.object(backfill_decisions.accounts, "accounts_serving", return_value=set()):
            self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["off_pixels"])
            self.assertEqual(exceptions.backfill_detail(world.opened, row_id, NOW + 200)["backfill"]["accounts"], [])
            with self.assertRaisesRegex(backfill_decisions.Conflict, "doesn't serve this person"):
                backfill_decisions.source_account(world.opened, row_id, world.account, None, NOW + 200)

    def test_a_photo_left_off_the_pixels_is_offered_nothing_more_while_its_row_still_has_its_reason(self):
        world, phone, removal = refused_pixels(self)
        removal.state, removal.reason = "refused", "the records changed"
        world.opened.commit()
        row_id = row_of(world, phone.id).id
        decided_on(world, row_id, "off_pixels")
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
            backfill_decisions.retry_pixels(world.opened, row_id, None, NOW + 200)

    def test_a_row_another_reason_or_outcome_holds_is_refused(self):
        world, item = unknown_account(self)
        row_id = row_of(world, item.id).id
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(outcome="exception"))
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        for choose in (lambda: backfill_decisions.off_pixels(world.opened, row_id, None, NOW + 200),
                       lambda: backfill_decisions.source_account(world.opened, row_id, world.account, None, NOW + 200)):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
                choose()
            world.opened.rollback()

    def test_a_phone_original_is_half_of_a_live_photo_by_its_linked_asset_or_by_the_other_half_beside_it(self):
        world = BackfillWorld(self)
        still_asset, _video_asset = world.phone_live()
        still_asset.offline = True
        world.backfill()
        still, video = (world.item(f"jo/originals/immich/2024/{name}") for name in ("IMG_7002.JPG", "IMG_7002.MOV"))
        row_id = row_of(world, still.id).id
        world.opened.execute(update(ImmichAsset).values(linked_asset_id=None, kind="photo"))
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        world.opened.execute(update(ImmichAsset).where(ImmichAsset.original_item_id == still.id).values(kind="live_video"))
        world.opened.execute(update(MediaItem).where(MediaItem.id == video.id).values(path="jo/originals/immich/2023/IMG_7002.MOV"))
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "single photo"):
            backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)

    def test_retry_the_exports_import_is_offered_only_for_a_failed_export_and_no_open_run(self):
        world, item, export = unfinished_photo(self, "failed")
        row_id = row_of(world, item.id).id
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["retry_import"])
        run, _created = run_requests.queue(world.opened, run_requests.BACKFILL, row_id, None, NOW + 200)
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        world.opened.delete(run)
        world.opened.execute(update(Export).where(Export.id == export.id).values(status="imported"))
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])

    def test_check_again_after_send_without_its_companions_waits_for_an_open_run_a_removal_and_is_gone_once_it_may_be_in_immich(self):
        world, item, _export = unfinished_photo(self, "expired")
        row_id = row_of(world, item.id).id
        decided_on(world, row_id, "send_alone")
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["check_again"])
        run, _created = run_requests.queue(world.opened, run_requests.BACKFILL, row_id, None, NOW + 200)
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        world.opened.delete(run)
        removal_of(world, item)
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        world.opened.execute(update(DuplicateRemoval).values(state="refused", reason="the records changed"))
        may_be_sent(world, item)
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])

    def test_each_choice_takes_the_write_lock_before_it_reads_what_it_decides_on(self):
        cases = [(unusable_phone(self, {"library_id": str(uuid.uuid4())}), "send_new"), (unknown_account(self), "source_account"),
                 (unknown_account(self), "off_pixels")]
        for (world, item), action in cases:
            with self.subTest(action=action):
                seen = []
                real_lock, real_more = backfill_decisions.db.write_lock, backfill_decisions.more_of
                with mock.patch.object(backfill_decisions.db, "write_lock", side_effect=lambda opened, seen=seen, lock=real_lock: (seen.append("lock"), lock(opened))[1]), \
                        mock.patch.object(backfill_decisions, "more_of", side_effect=lambda *args, seen=seen, more=real_more: (seen.append("read"), more(*args))[1]):
                    if action == "source_account":
                        backfill_decisions.source_account(world.opened, row_of(world, item.id).id, world.account, None, NOW + 200)
                    else:
                        getattr(backfill_decisions, action)(world.opened, row_of(world, item.id).id, None, NOW + 200)
                world.opened.rollback()
                self.assertEqual(seen[:2], ["lock", "read"])

    def test_no_run_moves_the_pixel_copies_of_a_photo_left_off_the_pixels(self):
        for reason in (None, "no_source_account"):
            with self.subTest(reason=reason):
                world, phone, removal = refused_pixels(self)
                removal.state, removal.reason = "refused", "the records changed"
                world.opened.commit()
                row_id = row_of(world, phone.id).id
                decided_on(world, row_id, "source_account", account_id=world.account)
                decided_on(world, row_id, "off_pixels")
                world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(reason=reason))
                world.opened.commit()
                if reason is None:
                    world.backfill(at=NOW + 400)
                else:
                    run_requests.queue(world.opened, run_requests.BACKFILL, row_id, None, NOW + 400)
                    world.opened.commit()
                    drained(world, NOW + 500)
                self.assertEqual(counted(world, ManagedPixelSource), 0)

    def test_a_held_receipt_is_read_again_from_the_phone_original_or_the_expired_exports_copy_only_where_the_owner_chose(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        backfill_decisions.send_to_immich(world.opened, row_of(world, phone.id).id, None, NOW + 200)
        world.opened.commit()
        held(world)
        cases = [(world, phone)]
        expired, item, _export = unfinished_photo(self, "expired")
        backfill_decisions.send_alone(expired.opened, row_of(expired, item.id).id, None, NOW + 200)
        expired.opened.commit()
        held(expired)
        cases.append((expired, item))
        for found_world, found in cases:
            with self.subTest(item=found.path):
                found_world.opened.expire_all()
                receipt = found_world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{found.id}")).one()
                intent, person = found_world.opened.get(ManagedImportIntent, receipt.intent_id), found_world.opened.get(Person, found.person_id)
                with contextlib.ExitStack() as stack:
                    source = hold_apply.backfill_source(found_world.opened, found_world.photos, stack, receipt, intent, person)
                    self.assertEqual(source.handle.read(), found_world.data(found))
        expired.opened.execute(delete(ManagedBackfillDecision))
        expired.opened.commit()
        receipt = expired.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{item.id}")).one()
        with contextlib.ExitStack() as stack, self.assertRaises(hold_apply.UnreadableSource):
            hold_apply.backfill_source(expired.opened, expired.photos, stack, receipt, expired.opened.get(ManagedImportIntent, receipt.intent_id),
                                       expired.opened.get(Person, item.person_id))
        world.opened.execute(update(MediaItem).where(MediaItem.id == phone.id).values(source="takeout"))
        world.opened.commit()
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{phone.id}")).one()
        with contextlib.ExitStack() as stack, self.assertRaises(hold_apply.UnreadableSource):
            hold_apply.backfill_source(world.opened, world.photos, stack, receipt, world.opened.get(ManagedImportIntent, receipt.intent_id),
                                       world.opened.get(Person, phone.person_id))

    def test_a_phone_original_beside_another_groups_video_in_the_same_folder_is_a_single_photo(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        world.original("jo", "immich/2024/IMG_7009.MOV", world.data(phone)[:64] + b"another group's video")
        world.index_all()
        row_id = row_of(world, phone.id).id
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["send_new"])
        world.original("jo", "immich/2024/IMG_7001.MOV", world.data(phone)[:64] + b"this photo's video")
        world.index_all()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])


def other_bytes(world, item):
    world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(sha1="c" * 40, bytes=item.bytes + 1))
    world.opened.commit()


def phone_copy(world, phone):
    world.opened.execute(delete(PixelCopy).where(PixelCopy.item_id == phone.id))
    world.opened.add(PixelCopy(pixel_id=world.pixel, item_id=phone.id, person_id=phone.person_id, state="queued", sha1=phone.sha1, bytes=phone.bytes,
                               queued_at=NOW, always_send=False))
    world.opened.commit()


def origins_of(world, item_id):
    world.opened.expire_all()
    version_id = row_of(world, item_id).version_id
    return version_id, set(world.opened.scalars(select(ManagedAssetOrigin.kind).where(ManagedAssetOrigin.version_id == version_id)))


class BytesBoundTests(unittest.TestCase):
    def test_a_last_choice_counts_only_for_the_bytes_it_was_made_for_and_earlier_choices_keep_theirs(self):
        cases = {"send_new": lambda: unusable_phone(self, {"library_id": str(uuid.uuid4())}), "send_to_immich": lambda: unrecorded_phone(self, in_immich=False),
                 "source_account": lambda: unknown_account(self), "off_pixels": lambda: unknown_account(self),
                 "retry_pixels": lambda: refused_pixels(self)[:2], "send_alone": lambda: unfinished_photo(self, "expired")[:2]}
        for action, made in cases.items():
            with self.subTest(action=action):
                world, item = made()
                row_id = row_of(world, item.id).id
                decided_on(world, row_id, action, **({"account_id": world.account} if action == "source_account" else {}))
                decided_on(world, row_id, "capture_time", **SLICE_14["capture_time"])
                world.opened.commit()
                self.assertIsNotNone(backfill.decided(world.opened, item.id, action))
                world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(bytes=item.bytes + 1))
                world.opened.commit()
                self.assertIsNone(backfill.decided(world.opened, item.id, action))
                other_bytes(world, item)
                self.assertIsNone(backfill.decided(world.opened, item.id, action))
                self.assertIsNotNone(backfill.decided(world.opened, item.id, "capture_time"))
                self.assertEqual(backfill_decisions.decided_of(world.opened, [item.id]).get(item.id), {"capture_time"})
                self.assertFalse(backfill.owner_sent(world.opened, item.id, backfill_decisions.MORE_FOR[action]))
                self.assertFalse(backfill.sent_alone(world.opened, item.id) or backfill.off_pixels(world.opened, item.id))
                self.assertEqual(backfill.live_choices(world.opened, [item.id]), {})

    def test_a_photo_sent_without_its_companions_for_other_bytes_waits_for_a_new_choice_before_a_run_takes_it(self):
        world, item, _export = unfinished_photo(self, "expired")
        decided_on(world, row_of(world, item.id).id, "send_alone")
        world.opened.commit()

        def taken():
            world.opened.expire_all()
            return item.id in set(world.opened.scalars(select(MediaItem.id).where(*backfill.left_to_do(world.jo(), item.id))))

        self.assertTrue(taken())
        other_bytes(world, item)
        self.assertFalse(taken())

    def test_an_account_chosen_for_other_bytes_keeps_no_copy_off_that_accounts_pixels_and_is_offered_again(self):
        world, item = unknown_account(self)
        row_id = row_of(world, item.id).id
        backfill_decisions.source_account(world.opened, row_id, world.account, None, NOW + 200)
        world.opened.commit()
        drained(world)
        first = world.opened.get(ManagedAssetVersion, row_of(world, item.id).version_id)
        self.assertTrue(pixel_source.returns_home(world.opened, first.id, world.account))
        second = ManagedAssetVersion(person_id=first.person_id, owner_id=first.owner_id, asset_id=str(uuid.uuid4()), sha1="c" * 40, bytes=first.bytes + 1,
                                     kind=first.kind, state=first.state, metadata_snapshot=first.metadata_snapshot, seen_at=NOW + 300, bytes_verified_at=NOW + 300)
        world.opened.add(second)
        world.opened.flush()
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(version_id=second.id, reason="no_source_account"))
        other_bytes(world, item)
        self.assertNotIn(world.account, pixel_source.takeout_accounts(world.opened, second.id))
        self.assertFalse(pixel_source.returns_home(world.opened, second.id, world.account))
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["source_account", "off_pixels"])
        backfill_decisions.source_account(world.opened, row_id, world.account, None, NOW + 400)
        world.opened.commit()
        self.assertIn(world.account, pixel_source.takeout_accounts(world.opened, second.id))

    def test_a_new_copy_chosen_for_other_bytes_is_not_sent_when_the_file_changes_before_its_run(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        row_id = row_of(world, phone.id).id
        backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        before = phone.sha1
        again = world.scratch_jpeg("phone-again.jpg", colour=(90, 60, 30), **MOMENT)
        world.original("jo", PHONE, again)
        world.index_all()
        changed = world.item(f"jo/originals/{PHONE}")
        self.assertEqual((changed.id, changed.sha1 != before), (phone.id, True))
        next(asset for asset in world.fake.state.assets if asset.name == "IMG_7001.JPG").data = again
        world.opened.execute(update(ImmichAsset).where(ImmichAsset.original_item_id == phone.id).values(sha1=changed.sha1))
        world.opened.commit()
        drained(world)
        self.assertEqual((world.uploads(), state(world, phone.id)), ([], ("exception", "unusable")))
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["send_new"])


class ReadFoldersTests(unittest.TestCase):
    def test_a_takeout_copy_is_never_read_from_the_immich_originals_folder_when_it_is_sent(self):
        world, item, export = unfinished_photo(self, "expired")
        backfill_decisions.send_alone(world.opened, row_of(world, item.id).id, None, NOW + 200)
        world.opened.commit()
        world.original("jo", f"immich/2024/{PHOTO}", world.data(item))
        moved = MediaItem(id=item.id, person_id=item.person_id, source="takeout", path=f"jo/originals/immich/2024/{PHOTO}", sha1=item.sha1, bytes=item.bytes,
                          export_id=item.export_id, indexed_at=item.indexed_at)
        run = backfill.Backfill(world.opened, world.settings, world.photos, world.jo(), None, NOW + 300, backfill.Tools())
        self.assertEqual(run.sent(moved, run.intent(world.opened.get(Export, export.id)), PHOTO), ("missing", None))
        self.assertEqual(counted(world, ManagedImportReceipt), 0)
        phone = MediaItem(person_id=item.person_id, source="phone", path=f"jo/originals/immich/2024/{PHOTO}", sha1=item.sha1, bytes=item.bytes)
        self.assertEqual([backfill.read_folders(world.jo(), found) for found in (item, moved, phone)],
                         [paths.GOOGLE_ONLY_FOLDERS, paths.GOOGLE_ONLY_FOLDERS, paths.BACKFILL_FOLDERS])


class PhoneOriginTests(unittest.TestCase):
    def test_a_phone_original_the_owner_sends_is_recorded_as_from_the_phone_and_its_pixel_copies_always_go(self):
        sent = {"send_new": lambda: unusable_phone(self, {"library_id": str(uuid.uuid4())}), "send_to_immich": lambda: unrecorded_phone(self, in_immich=False)}
        for action, made in sent.items():
            with self.subTest(action=action):
                world, phone = made()
                phone_copy(world, phone)
                getattr(backfill_decisions, action)(world.opened, row_of(world, phone.id).id, None, NOW + 200)
                world.opened.commit()
                drained(world)
                self.assertEqual(state(world, phone.id), ("mapped", None))
                version_id, kinds = origins_of(world, phone.id)
                self.assertEqual(kinds, {"other", "phone"})
                self.assertTrue(pixel_source.phone_origin(world.opened, version_id))
                self.assertEqual(world.opened.scalars(select(PixelCopy.always_send).where(PixelCopy.item_id == phone.id)).all(), [True])

    def test_a_takeout_copy_sent_alone_is_not_recorded_as_from_the_phone(self):
        world, item, _export = unfinished_photo(self, "expired")
        backfill_decisions.send_alone(world.opened, row_of(world, item.id).id, None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual(origins_of(world, item.id)[1], {"takeout"})


class StoredCopiesTests(unittest.TestCase):
    def stored(self, world, phone, count):
        for _ in range(count):
            world.opened.add(ImmichAsset(person_id=phone.person_id, asset_id=str(uuid.uuid4()), kind="photo", status="stored", sha1=phone.sha1,
                                         original_item_id=phone.id, seen_at=NOW))
        world.opened.commit()

    def test_send_it_to_immich_is_offered_when_immich_holds_no_copy_and_refused_when_it_holds_two_or_more(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        row_id = row_of(world, phone.id).id
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["send_to_immich"])
        for count in (2, 3):
            with self.subTest(count=count):
                world.opened.execute(delete(ImmichAsset).where(ImmichAsset.original_item_id == phone.id))
                self.stored(world, phone, count)
                self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
                self.assertEqual(exceptions.backfill_detail(world.opened, row_id, NOW + 200)["actions"], ["check_again"])
                with self.assertRaisesRegex(backfill_decisions.Conflict, "more than one copy"):
                    backfill_decisions.send_to_immich(world.opened, row_id, None, NOW + 200)
                world.opened.rollback()

    def test_a_standing_choice_to_send_it_to_immich_sends_nothing_once_immich_holds_two_copies(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        row_id = row_of(world, phone.id).id
        backfill_decisions.send_to_immich(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        self.stored(world, phone, 2)
        before = len(world.uploads())
        drained(world)
        self.assertEqual((len(world.uploads()) - before, state(world, phone.id)), (0, ("exception", "not_in_immich")))


class RunRecheckTests(unittest.TestCase):
    def test_a_phone_original_whose_video_turns_up_before_its_run_is_not_sent_alone_and_keeps_needing_you(self):
        cases = {"send_to_immich": lambda: unrecorded_phone(self, in_immich=False), "send_new": lambda: unusable_phone(self, {"library_id": str(uuid.uuid4())})}
        for action, made in cases.items():
            with self.subTest(action=action):
                world, phone = made()
                row_id, reason = row_of(world, phone.id).id, row_of(world, phone.id).reason
                getattr(backfill_decisions, action)(world.opened, row_id, None, NOW + 200)
                world.opened.commit()
                world.original("jo", "immich/2024/IMG_7001.MOV", world.data(phone)[:64] + b"this photo's video")
                world.index_all()
                before, assets = len(world.uploads()), len(world.fake.state.assets)
                drained(world)
                self.assertEqual((len(world.uploads()) - before, len(world.fake.state.assets) - assets), (0, 0))
                self.assertEqual(state(world, phone.id), ("exception", reason))
                self.assertEqual(world.opened.scalars(select(ManagedImportReceipt.id).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{phone.id}")).all(), [])
                self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
                with self.assertRaisesRegex(backfill_decisions.Conflict, "single photo"):
                    getattr(backfill_decisions, action)(world.opened, row_id, None, NOW + 400)
                world.opened.rollback()

    def test_a_video_indexed_while_the_send_reads_the_file_stops_it_under_the_lock(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        row_id = row_of(world, phone.id).id
        backfill_decisions.send_to_immich(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        real = backfill.Backfill.receipt

        def late(run, intent, item, handle):
            run.opened.add(MediaItem(person_id=item.person_id, source="phone", path="jo/originals/immich/2024/IMG_7001.MOV", sha1="d" * 40, bytes=5,
                                     indexed_at=NOW))
            run.opened.commit()
            return real(run, intent, item, handle)

        before = len(world.uploads())
        with mock.patch.object(backfill.Backfill, "receipt", late):
            drained(world)
        world.opened.expire_all()
        receipts = world.opened.scalars(select(ManagedImportReceipt.asset_id).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{phone.id}")).all()
        self.assertEqual((len(world.uploads()) - before, receipts), (0, [None]))
        self.assertEqual(state(world, phone.id), ("exception", "not_in_immich"))

    def test_a_photo_chosen_to_go_without_its_companions_is_not_sent_once_it_has_a_motion_state_or_left_its_folder(self):
        for change in ({"motion": "differs"}, {"path": f"jo/elsewhere/{PHOTO}"}):
            with self.subTest(change=change):
                world, item, _export = unfinished_photo(self, "expired")
                row_id = row_of(world, item.id).id
                backfill_decisions.send_alone(world.opened, row_id, None, NOW + 200)
                world.opened.commit()
                if "motion" in change:
                    world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(**change))
                else:
                    world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(**change))
                world.opened.commit()
                drained(world)
                self.assertEqual((world.uploads(), counted(world, ManagedImportReceipt)), ([], 0))
                self.assertEqual(row_of(world, item.id).outcome, "exception")


def late(change):
    real = backfill.Backfill.receipt

    def receipt(run, intent, item, handle):
        found = real(run, intent, item, handle)
        change(run.opened, item)
        run.opened.commit()
        return found
    return mock.patch.object(backfill.Backfill, "receipt", receipt)


class UploadRecheckTests(unittest.TestCase):
    def sent_receipt(self, world, item):
        world.opened.expire_all()
        rows = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{item.id}")).all()
        return [(row.state, row.asset_id) for row in rows]

    def test_a_phone_original_whose_video_or_transfer_turns_up_after_its_receipt_is_never_uploaded(self):
        changes = {"video": lambda opened, item: opened.add(MediaItem(person_id=item.person_id, source="phone", path="jo/originals/immich/2024/IMG_7001.MOV",
                                                                      sha1="d" * 40, bytes=5, indexed_at=NOW)),
                   "transfer": lambda opened, item: record_transfer(opened, item)}
        for label, change in changes.items():
            with self.subTest(label):
                world, phone = unrecorded_phone(self, in_immich=False)
                backfill_decisions.send_to_immich(world.opened, row_of(world, phone.id).id, None, NOW + 200)
                world.opened.commit()
                before = len(world.uploads())
                with late(change):
                    drained(world)
                self.assertEqual(len(world.uploads()) - before, 0)
                self.assertEqual(self.sent_receipt(world, phone), [("prepared", None)])

    def test_a_photo_sent_without_its_companions_that_gains_a_motion_state_after_its_receipt_is_never_uploaded(self):
        world, item, _export = unfinished_photo(self, "expired")
        row_id = row_of(world, item.id).id
        backfill_decisions.send_alone(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        with late(lambda opened, _item: opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(motion="differs"))):
            drained(world)
        self.assertEqual(world.uploads(), [])
        self.assertEqual(self.sent_receipt(world, item), [("prepared", None)])


REAL_INTEND = managed_metadata.intend


def no_instant(*args, **kwargs):
    return dataclasses.replace(REAL_INTEND(*args, **kwargs), hold="no_instant", taken_utc=None, latitude=None, longitude=None)


def held(world):
    with mock.patch.object(managed_metadata, "intend", no_instant):
        drained(world)


def record_transfer(opened, item):
    opened.execute(insert(Transfer).values(id=1, source_person_id=item.person_id, target_person_id=item.person_id + 1, created_at=NOW, updated_at=NOW))
    opened.execute(insert(TransferItem).values(transfer_id=1, source_person_id=item.person_id, source_asset_id="a1", source_sha1=item.sha1, state="trashed",
                                               trash_requested_at=NOW, trashed_at=NOW, created_at=NOW, updated_at=NOW))


if __name__ == "__main__":
    unittest.main()
