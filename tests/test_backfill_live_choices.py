import unittest
import uuid
from datetime import datetime
from pathlib import PurePosixPath
from unittest import mock

from sqlalchemy import delete, event, func, select, update

from darkroom.domain import (backfill, backfill_decisions, backfill_live, exceptions, managed_compound, managed_upload, media, retention_gate, run_requests, takeout_copies, third_copies,
                             xmp)
from darkroom.storage.models import (DedupeDecision, DuplicateRemoval, Event, ManagedBackfillDecision, ManagedBackfillItem, ManagedCompound,
                                     ManagedImportIntent, ManagedImportReceipt, MediaItem, Person, RunRequest)
from tests.fakes.immich import FakeAsset
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import NO_PAUSE, OWNER, BackfillWorld, live_only
from tests.test_backfill_actions import immich_writes, row_of
from tests.test_managed_ingest import KEY, SECRET
from tests.test_run_now import request_of, result_of, runner

STILL, VIDEO, OTHER = "IMG_3001.HEIC", "IMG_3001.MOV", "IMG_3001.MP4"


def ambiguous(builder):
    builder.live_photo("IMG_3001", part=0)
    builder.video(OTHER)


def one_half_each(world):
    def build(builder):
        still = builder.image_bytes(".HEIC")
        world.original("jo", "IMG_3002.HEIC", still)
        builder.photo("IMG_3002.HEIC", data=still, part=0)
        builder.add("IMG_3002.MOV", builder.video_bytes(), "Photos from 2019", 0, "json", None, None, "")
        builder.manifest.live_pairs["IMG_3002.MOV"] = "IMG_3002.HEIC"
    return build


def ambiguous_world(test):
    world = BackfillWorld(test)
    world.run_managed(ambiguous, parts=1)
    world.backfill()
    test.assertEqual(world.report(), {"live_ambiguous": [STILL, VIDEO, OTHER]})
    return world


EARLIER_VERSION = mock.patch.object(backfill.Backfill, "leave_trashed_pair", return_value=managed_compound.CONFLICT)


def trashed_world(test):
    world = BackfillWorld.ran(test, live_only, 1)[0]
    video = world.google_only_item(VIDEO)
    asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video), kind="VIDEO", trashed=True)
    world.fake.add_asset(asset)
    with EARLIER_VERSION:
        world.backfill()
    tried = update(ManagedImportReceipt).where(ManagedImportReceipt.resource_key.startswith(backfill.SOURCE)).values(send_attempts=1)
    world.opened.execute(tried)
    world.opened.commit()
    test.assertEqual(world.report(), {"compound_conflict": [STILL, VIDEO]})
    return world, asset


def drained(world, at=NOW + 300):
    runner(world, at=at, backfill_tools=NO_PAUSE).drain(world.opened)
    world.opened.expire_all()


def row_id(world, name):
    return row_of(world, world.google_only_item(name).id).id


def outcome(world, name):
    row = row_of(world, world.google_only_item(name).id)
    return row.outcome, row.reason


def assets(world, trashed=None):
    return sorted((VIDEO if asset is trashed else asset.name, asset.kind, asset.live_video_id is not None, asset.visibility, asset.trashed) for asset in world.fake.state.assets)


def live_events(world):
    world.opened.expire_all()
    return world.opened.execute(select(Event.type, Event.subject, Event.detail).where(Event.type.in_([kind for kind, _ in backfill_decisions.LIVE_EVENTS.values()]))
                                .order_by(Event.id)).all()


class ChooseTheCompanionTests(unittest.TestCase):
    def test_the_chosen_pair_goes_as_one_live_photo_and_the_video_left_over_offers_only_a_separate_send(self):
        world = ambiguous_world(self)
        before = world.library()
        still_row, video_row, other_row = (row_id(world, name) for name in (STILL, VIDEO, OTHER))
        self.assertEqual([found["id"] for found in backfill_decisions.companions_of(world.opened, still_row)], [video_row, other_row])
        self.assertEqual([found["name"] for found in backfill_decisions.companions_of(world.opened, video_row)], [STILL])
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), ["companion", "split"])
        with no_leaks(self, KEY, SECRET, world.fake.url, "IMG_3001"):
            _decision, run = backfill_decisions.companion(world.opened, still_row, video_row, None, NOW + 200)
            world.opened.commit()
            drained(world)
        self.assertEqual(request_of(world.opened, run.id), ("done", "backfill", "done"))
        self.assertEqual((outcome(world, STILL), outcome(world, VIDEO), outcome(world, OTHER)), (("mapped", None), ("mapped", None), ("exception", "live_ambiguous")))
        still = next(asset for asset in world.fake.state.assets if asset.name == STILL)
        video = next(asset for asset in world.fake.state.assets if asset.name == VIDEO)
        self.assertEqual((still.live_video_id, video.visibility, len(world.fake.state.assets)), (video.id, "hidden", 2))
        self.assertEqual((backfill_decisions.companions_of(world.opened, other_row), backfill_decisions.live_offers(world.opened, other_row)), ([], ["split"]))
        self.assertEqual([(kind, subject) for kind, subject, _ in live_events(world)],
                         [("backfill_companion", f"backfill {still_row}"), ("backfill_companion", f"backfill {video_row}")])
        _decision, run = backfill_decisions.split(world.opened, other_row, None, NOW + 400)
        world.opened.commit()
        drained(world, NOW + 500)
        self.assertEqual(outcome(world, OTHER), ("mapped", None))
        self.assertEqual(assets(world), [(STILL, "IMAGE", True, "timeline", False), (VIDEO, "VIDEO", False, "hidden", False), (OTHER, "VIDEO", False, "timeline", False)])
        self.assertEqual((world.library(), [method for method, _ in immich_writes(world) if method != "POST"]), (before, []))

    def test_a_companion_from_elsewhere_twice_or_while_a_run_is_open_is_refused_and_records_nothing(self):
        world = ambiguous_world(self)
        still_row, video_row, other_row = (row_id(world, name) for name in (STILL, VIDEO, OTHER))
        for chosen in (still_row, 999_999):
            with self.subTest(chosen=chosen), self.assertRaisesRegex(backfill_decisions.Conflict, "can't be this one's companion"):
                backfill_decisions.companion(world.opened, still_row, chosen, None, NOW + 200)
            world.opened.rollback()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "can't be this one's companion"):
            backfill_decisions.companion(world.opened, video_row, other_row, None, NOW + 200)
        world.opened.rollback()
        backfill_decisions.companion(world.opened, still_row, video_row, None, NOW + 200)
        world.opened.commit()
        for row, refused in ((still_row, "checking this photo again"), (video_row, "already chose")):
            with self.subTest(row=row), self.assertRaisesRegex(backfill_decisions.Conflict, refused):
                backfill_decisions.companion(world.opened, row, other_row, None, NOW + 210)
            world.opened.rollback()
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision)), 2)
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(RunRequest)), 1)

    def test_a_companion_whose_pair_changes_before_the_run_sends_nothing(self):
        world = ambiguous_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        backfill_decisions.companion(world.opened, still_row, video_row, None, NOW + 200)
        world.opened.commit()
        video = world.google_only_item(VIDEO)
        video.sha1 = "f" * 40
        world.opened.commit()
        drained(world)
        self.assertEqual((world.uploads(), world.opened.scalar(select(func.count()).select_from(ManagedCompound))), ([], 0))


class SendSeparatelyTests(unittest.TestCase):
    def test_splitting_from_the_still_sends_it_and_every_candidate_alone_with_nothing_linked_or_hidden(self):
        world = ambiguous_world(self)
        before = world.library()
        still_row = row_id(world, STILL)
        with no_leaks(self, KEY, SECRET, world.fake.url, "IMG_3001"):
            backfill_decisions.split(world.opened, still_row, None, NOW + 200)
            world.opened.commit()
            drained(world)
        self.assertEqual({name: outcome(world, name) for name in (STILL, VIDEO, OTHER)}, dict.fromkeys((STILL, VIDEO, OTHER), ("mapped", None)))
        self.assertEqual(assets(world), [(STILL, "IMAGE", False, "timeline", False), (VIDEO, "VIDEO", False, "timeline", False),
                                         (OTHER, "VIDEO", False, "timeline", False)])
        self.assertEqual((world.library(), world.opened.scalar(select(func.count()).select_from(ManagedCompound))), (before, 0))
        self.assertEqual(len(live_events(world)), 3)
        world.backfill(at=NOW + 600)
        self.assertEqual((world.report(), len(world.uploads())), ({}, 3))


class SendTheHalfAloneTests(unittest.TestCase):
    def test_the_half_that_is_here_is_sent_alone_and_the_original_beside_it_is_untouched(self):
        world = BackfillWorld(self)
        world.run_managed(one_half_each(world), parts=1)
        world.backfill()
        self.assertEqual(world.report(), {"live_partial": ["IMG_3002.MOV"]})
        before = world.library()
        row = row_id(world, "IMG_3002.MOV")
        self.assertEqual(backfill_decisions.live_offers(world.opened, row), ["half_alone"])
        backfill_decisions.half_alone(world.opened, row, None, NOW + 200)
        world.opened.commit()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "checking this photo again"):
            backfill_decisions.half_alone(world.opened, row, None, NOW + 210)
        world.opened.rollback()
        drained(world)
        self.assertEqual((outcome(world, "IMG_3002.MOV"), world.report()), (("mapped", None), {}))
        self.assertEqual(assets(world), [("IMG_3002.MOV", "VIDEO", False, "timeline", False)])
        self.assertEqual(world.library(), before)
        with self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
            backfill_decisions.half_alone(world.opened, row, None, NOW + 400)


class CompoundConflictTests(unittest.TestCase):
    def test_accepting_immichs_parts_leaves_the_trashed_half_in_the_trash_and_sends_the_other_alone(self):
        world, trashed = trashed_world(self)
        before = world.library()
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), ["accept_parts", "new_live"])
        with no_leaks(self, KEY, SECRET, world.fake.url, "IMG_3001"):
            _decision, run = backfill_decisions.accept_parts(world.opened, still_row, None, NOW + 200)
            world.opened.commit()
            drained(world)
        self.assertEqual((outcome(world, STILL), outcome(world, VIDEO)), (("mapped", None), ("declined", None)))
        self.assertEqual(assets(world, trashed), [(STILL, "IMAGE", False, "timeline", False), (VIDEO, "VIDEO", False, "timeline", True)])
        self.assertEqual((trashed.trashed, world.library()), (True, before))
        self.assertEqual([method for method, _ in immich_writes(world) if method != "POST"], [])
        self.assertEqual([subject for _, subject, _ in live_events(world)], [f"backfill {still_row}", f"backfill {video_row}"])
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(RunRequest)), 2)
        self.assertEqual(result_of(world.opened, run.id), "Backfill: Immich holds it now.")

    def test_a_new_live_photo_is_checked_again_and_stays_held_while_immich_still_has_the_trashed_half(self):
        world, trashed = trashed_world(self)
        still_row = row_id(world, STILL)
        uploads = len(world.uploads())
        backfill_decisions.new_live(world.opened, still_row, None, NOW + 200)
        world.opened.commit()
        self.assertIsNone(world.opened.scalar(select(ManagedCompound.hold)))
        drained(world)
        self.assertEqual((world.report(), len(world.uploads()), trashed.trashed), ({"compound_conflict": [STILL, VIDEO]}, uploads, True))
        self.assertEqual(world.opened.scalar(select(ManagedCompound.hold)), managed_compound.CONFLICT)
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), ["accept_parts", "new_live"])

    def test_a_new_live_photo_goes_linked_once_immich_no_longer_holds_the_trashed_half(self):
        world, trashed = trashed_world(self)
        before = world.library()
        world.fake.state.assets.remove(trashed)
        backfill_decisions.new_live(world.opened, row_id(world, VIDEO), None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual((outcome(world, STILL), outcome(world, VIDEO)), (("mapped", None), ("mapped", None)))
        self.assertEqual(assets(world), [(STILL, "IMAGE", True, "timeline", False), (VIDEO, "VIDEO", False, "hidden", False)])
        self.assertEqual((world.library(), [method for method, _ in immich_writes(world) if method != "POST"]), (before, []))

    def test_once_accepted_no_other_live_choice_is_taken_and_a_pair_with_nothing_held_cannot_be_sent_again(self):
        world, _trashed = trashed_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        backfill_decisions.accept_parts(world.opened, still_row, None, NOW + 200)
        world.opened.commit()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "checking this photo again"):
            backfill_decisions.new_live(world.opened, video_row, None, NOW + 205)
        world.opened.rollback()
        world.opened.execute(delete(RunRequest))
        world.opened.commit()
        for action in (backfill_decisions.accept_parts, backfill_decisions.new_live):
            with self.subTest(action=action.__name__), self.assertRaisesRegex(backfill_decisions.Conflict, "already chose"):
                action(world.opened, video_row, None, NOW + 210)
            world.opened.rollback()
        self.assertEqual((backfill_decisions.live_offers(world.opened, video_row), world.opened.scalar(select(ManagedCompound.hold))), ([], "compound_conflict"))
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision)), 2)

    def test_send_as_a_new_live_photo_is_refused_once_nothing_of_the_pair_is_held(self):
        world, _trashed = trashed_world(self)
        still_row = row_id(world, STILL)
        compound = world.opened.scalars(select(ManagedCompound)).one()
        self.assertTrue(managed_compound.release_conflict(world.opened, compound.id))
        world.opened.commit()
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), ["accept_parts"])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "holds no Live Photo of this pair"):
            backfill_decisions.new_live(world.opened, still_row, None, NOW + 220)
        world.opened.rollback()
        self.assertFalse(managed_compound.release_conflict(world.opened, compound.id))


class OfferedOnlyTests(unittest.TestCase):
    def test_each_live_choice_is_refused_for_another_reason_and_records_nothing(self):
        world = ambiguous_world(self)
        still_row = row_id(world, STILL)
        for action in (backfill_decisions.half_alone, backfill_decisions.accept_parts, backfill_decisions.new_live):
            with self.subTest(action=action.__name__), self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
                action(world.opened, still_row, None, NOW + 200)
            world.opened.rollback()
        with self.assertRaises(backfill_decisions.NoSuchItem):
            backfill_decisions.split(world.opened, 999_999, None, NOW + 200)
        world.opened.rollback()
        self.assertEqual((world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision)), live_events(world)), (0, []))
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(MediaItem)), 3)


def may_be_sent(world, name):
    item = world.google_only_item(name)
    intent = world.opened.scalars(select(ManagedImportIntent).where(ManagedImportIntent.person_id == item.person_id, ManagedImportIntent.kind == backfill.KIND)).first()
    if intent is None:
        intent = ManagedImportIntent(person_id=item.person_id, kind=backfill.KIND, owner_id="copied-owner", resource_manifest=backfill.MANIFEST, created_at=NOW)
        world.opened.add(intent)
        world.opened.flush()
    world.opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=f"{backfill.KEY}{item.id}", compound_key=f"{backfill.KEY}{item.id}", source_sha1=item.sha1,
                                          expected_bytes=item.bytes, expected_metadata="{}", updated_at=NOW))
    world.opened.commit()
    return item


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


class GuardTests(unittest.TestCase):
    def test_a_companion_named_by_one_half_only_pairs_nothing(self):
        world = ambiguous_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        still = row_of(world, world.google_only_item(STILL).id)
        world.opened.add(ManagedBackfillDecision(backfill_item_id=still_row, action="companion", prior_reason="live_ambiguous", prior_since=still.since,
                                                 decided_at=NOW + 200, companion_id=video_row))
        world.opened.commit()
        run_requests.queue(world.opened, run_requests.BACKFILL, still_row, None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual((world.report(), world.fake.state.assets), ({"live_ambiguous": [STILL, VIDEO, OTHER]}, []))
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedCompound)), 0)

    def test_once_its_companion_is_chosen_neither_half_is_offered_another_choice(self):
        world = ambiguous_world(self)
        still_row, video_row, other_row = (row_id(world, name) for name in (STILL, VIDEO, OTHER))
        backfill_decisions.companion(world.opened, still_row, video_row, None, NOW + 200)
        world.opened.execute(delete(RunRequest))
        world.opened.commit()
        self.assertEqual(backfill_decisions.live_offers_of(world.opened, [still_row, video_row, other_row]), {still_row: [], video_row: [], other_row: ["split"]})

    def test_a_chosen_pair_is_one_still_and_one_video_of_one_export(self):
        def item(number, name, export=1):
            return MediaItem(id=number, path=f"jo/google-only/{name}", export_id=export)
        self.assertEqual(backfill.chosen_pair(item(2, VIDEO), item(1, STILL)), backfill_live.Pair(1, 2, 1))
        for still, video in ((item(1, STILL), item(2, VIDEO, 2)), (item(1, STILL), item(2, "IMG_3001.JPG")), (item(1, VIDEO), item(2, OTHER)),
                             (item(1, STILL, None), item(2, VIDEO, None))):
            with self.subTest(still=still.path, video=video.path):
                self.assertIsNone(backfill.chosen_pair(still, video))

    def test_the_owners_pair_is_checked_again_before_it_is_sent(self):
        world = ambiguous_world(self)
        backfill_decisions.companion(world.opened, row_id(world, STILL), row_id(world, VIDEO), None, NOW + 200)
        world.opened.commit()
        with mock.patch.object(backfill, "owner_paired", return_value=False):
            drained(world)
        self.assertEqual(world.fake.state.assets, [])
        self.assertNotEqual(outcome(world, STILL)[0], "mapped")


    def test_accepting_immichs_parts_leaves_out_a_half_already_chosen_to_go_alone(self):
        world, _trashed = trashed_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        world.opened.add(ManagedBackfillDecision(backfill_item_id=video_row, action="split", prior_reason="live_ambiguous", prior_since=NOW, decided_at=NOW + 100))
        world.opened.commit()
        backfill_decisions.accept_parts(world.opened, still_row, None, NOW + 200)
        world.opened.commit()
        self.assertEqual(world.opened.execute(select(ManagedBackfillDecision.backfill_item_id, ManagedBackfillDecision.action).order_by(ManagedBackfillDecision.id)).all(),
                         [(video_row, "split"), (still_row, "accept_parts")])
        self.assertEqual(world.opened.scalars(select(RunRequest.item_id)).all(), [still_row])


class MayBeSentTests(unittest.TestCase):
    def test_a_half_that_may_already_be_in_immich_is_offered_no_send_and_no_companion_and_refused_one(self):
        world = ambiguous_world(self)
        still_row, video_row, other_row = (row_id(world, name) for name in (STILL, VIDEO, OTHER))
        may_be_sent(world, OTHER)
        self.assertEqual([found["name"] for found in backfill_decisions.companions_of(world.opened, still_row)], [VIDEO])
        self.assertEqual(backfill_decisions.live_offers_of(world.opened, [still_row, other_row]), {still_row: ["companion", "split"], other_row: []})
        for choose in (lambda: backfill_decisions.split(world.opened, other_row, None, NOW + 200),
                       lambda: backfill_decisions.companion(world.opened, still_row, other_row, None, NOW + 200)):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "may already be in Immich|can't be this one's companion"):
                choose()
            world.opened.rollback()
        may_be_sent(world, STILL)
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), [])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "may already be in Immich"):
            backfill_decisions.companion(world.opened, still_row, video_row, None, NOW + 200)
        world.opened.rollback()
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision)), 0)

    def test_the_half_that_is_here_is_not_sent_alone_once_it_may_already_be_in_immich(self):
        world = BackfillWorld(self)
        world.run_managed(one_half_each(world), parts=1)
        world.backfill()
        row = row_id(world, "IMG_3002.MOV")
        may_be_sent(world, "IMG_3002.MOV")
        self.assertEqual(backfill_decisions.live_offers(world.opened, row), [])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "may already be in Immich"):
            backfill_decisions.half_alone(world.opened, row, None, NOW + 200)
        world.opened.rollback()
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision)), 0)

    def test_a_pair_held_for_a_conflict_may_be_in_immich_and_is_still_offered_what_answers_it(self):
        world, _trashed = trashed_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        self.assertTrue(backfill.copied(world.opened, world.google_only_item(STILL).id))
        self.assertEqual(backfill_decisions.live_offers_of(world.opened, [still_row, video_row]), {still_row: ["accept_parts", "new_live"], video_row: ["accept_parts", "new_live"]})

    def test_no_choice_is_offered_for_a_photo_whose_run_is_open(self):
        world = ambiguous_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        run_requests.queue(world.opened, run_requests.BACKFILL, still_row, None, NOW + 200)
        world.opened.commit()
        self.assertEqual(backfill_decisions.live_offers_of(world.opened, [still_row, video_row]), {still_row: [], video_row: ["split"]})

    def test_the_list_asks_the_same_number_of_questions_however_many_rows_it_shows(self):
        world = ambiguous_world(self)
        rows = [row_id(world, name) for name in (STILL, VIDEO, OTHER)]
        world.opened.expire_all()
        one, asked_once = statements(world, lambda: backfill_decisions.live_offers_of(world.opened, rows[:1]))
        world.opened.expire_all()
        every, asked_all = statements(world, lambda: backfill_decisions.live_offers_of(world.opened, rows))
        self.assertEqual((one, every), ({rows[0]: ["companion", "split"]}, {key: ["companion", "split"] for key in rows}))
        self.assertEqual(asked_once, asked_all)


class RunLineTests(unittest.TestCase):
    def test_each_choice_says_what_its_run_did(self):
        world = ambiguous_world(self)
        _decision, run = backfill_decisions.companion(world.opened, row_id(world, STILL), row_id(world, VIDEO), None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual((request_of(world.opened, run.id), result_of(world.opened, run.id)), (("done", "backfill", "done"), "Backfill: Immich holds it now."))
        _decision, run = backfill_decisions.split(world.opened, row_id(world, OTHER), None, NOW + 400)
        world.opened.commit()
        drained(world, NOW + 500)
        self.assertEqual(result_of(world.opened, run.id), "Backfill: Immich holds it now.")

    def test_accepting_immichs_parts_says_the_trashed_half_stays_in_the_trash(self):
        world, _trashed = trashed_world(self)
        video_row = row_id(world, VIDEO)
        _decision, _run = backfill_decisions.accept_parts(world.opened, row_id(world, STILL), None, NOW + 200)
        world.opened.commit()
        drained(world)
        video_run = world.opened.scalars(select(RunRequest).where(RunRequest.item_id == video_row)).one()
        self.assertEqual((request_of(world.opened, video_run.id), result_of(world.opened, video_run.id)),
                         (("done", "backfill", "done"), "Backfill: Immich's copy is in its trash, so Darkroom leaves it there and sends nothing."))

    def test_a_new_live_photo_held_again_says_it_still_needs_a_look(self):
        world, _trashed = trashed_world(self)
        _decision, run = backfill_decisions.new_live(world.opened, row_id(world, STILL), None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual((request_of(world.opened, run.id), result_of(world.opened, run.id)),
                         (("done", "backfill", "unchanged"), "Backfill: tried again; it still needs a look."))



HISTORIES = ("none", "send_as_is", "capture_time", "safe_name", "leave_out", "companion", "split", "half_alone", "accept_parts", "new_live", "partner_companion",
             "partner_split", "partner_accept_parts", "partner_running", "copied", "partner_copied", "removing", "partner_removing", "companion_then_alone",
             "partner_companion_then_alone")
SLICE_14 = {"send_as_is": {"prior_sha1": "0" * 40, "prior_bytes": 5, "sha1": "1" * 40, "bytes": 5}, "capture_time": {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"},
            "safe_name": {"upload_name": "photo.heic"}, "leave_out": {"undone_at": NOW + 150}}
ROUTES = {"split": backfill_decisions.split, "half_alone": backfill_decisions.half_alone, "accept_parts": backfill_decisions.accept_parts,
          "new_live": backfill_decisions.new_live}


def decided_on(world, row_number, action, **values):
    row = world.opened.get(ManagedBackfillItem, row_number)
    world.opened.add(ManagedBackfillDecision(backfill_item_id=row_number, action=action, prior_reason=row.reason or "missing", prior_since=row.since,
                                             decided_at=NOW + (80 if action == "leave_out" else 100), **values))


def removing(world, name):
    item = world.google_only_item(name)
    world.opened.add(DuplicateRemoval(person_id=item.person_id, kept_item_id=None, removed_item_id=item.id, kept_path="jo/originals/immich/kept.jpg", kept_sha1="1" * 40,
                                      removed_path=item.path, removed_sha1=item.sha1, removed_source="takeout", rule="phone_better", tier=2, state="pending",
                                      created_at=NOW))


def earlier(world, history, target, partner, third):
    rows = {name: row_id(world, name) for name in (target, partner, third) if name is not None}
    mine = rows[target]
    if history in SLICE_14:
        decided_on(world, mine, history, **SLICE_14[history])
    elif history == "companion" and partner is not None:
        decided_on(world, mine, "companion", companion_id=rows[partner])
        decided_on(world, rows[partner], "companion", companion_id=mine)
    elif history in ("companion_then_alone", "partner_companion_then_alone") and partner is not None:
        decided_on(world, mine, "companion", companion_id=rows[partner])
        decided_on(world, rows[partner], "companion", companion_id=mine)
        world.opened.commit()
        decided_on(world, mine if history == "companion_then_alone" else rows[partner], "half_alone")
    elif history in ("split", "half_alone", "accept_parts", "new_live"):
        decided_on(world, mine, history)
    elif history == "partner_companion" and third is not None:
        decided_on(world, rows[partner], "companion", companion_id=rows[third])
        decided_on(world, rows[third], "companion", companion_id=rows[partner])
    elif history in ("partner_split", "partner_accept_parts") and partner is not None:
        decided_on(world, rows[partner], history.removeprefix("partner_"))
    elif history == "partner_running" and partner is not None:
        run_requests.queue(world.opened, run_requests.BACKFILL, rows[partner], None, NOW + 200)
    elif history in ("copied", "partner_copied") and (history == "copied" or partner is not None):
        world.opened.commit()
        may_be_sent(world, target if history == "copied" else partner)
    elif history in ("removing", "partner_removing") and (history == "removing" or partner is not None):
        removing(world, target if history == "removing" else partner)
    world.opened.commit()


def forgotten(world, receipts, intents):
    world.opened.rollback()
    for table in (ManagedBackfillDecision, RunRequest, DuplicateRemoval):
        world.opened.execute(delete(table))
    world.opened.execute(delete(ManagedImportReceipt).where(ManagedImportReceipt.id.not_in(receipts)))
    world.opened.execute(delete(ManagedImportIntent).where(ManagedImportIntent.id.not_in(intents)))
    world.opened.commit()


def answers(world, target, others):
    world.opened.expire_all()
    listed = exceptions.backfill_rows(world.opened, [target], NOW + 300)[target]["actions"]
    detail = exceptions.backfill_detail(world.opened, target, NOW + 300)
    accepted = {}
    paired = set()
    for other in others:
        try:
            backfill_decisions.companion(world.opened, target, other, None, NOW + 300)
            paired.add(other)
        except backfill_decisions.Conflict:
            pass
        world.opened.rollback()
    accepted["companion"] = bool(paired)
    for action, choose in ROUTES.items():
        try:
            choose(world.opened, target, None, NOW + 300)
            accepted[action] = True
        except backfill_decisions.Conflict:
            accepted[action] = False
        world.opened.rollback()
    return listed, detail["actions"], accepted, {found["id"] for found in detail["backfill"]["companions"]}, paired


class AgreementTests(unittest.TestCase):
    def table(self, world, target, partner=None, third=None):
        receipts = set(world.opened.scalars(select(ManagedImportReceipt.id)))
        intents = set(world.opened.scalars(select(ManagedImportIntent.id)))
        others = [row_id(world, name) for name in (partner, third) if name is not None]
        found = {}
        for history in HISTORIES:
            with self.subTest(target=target, history=history):
                earlier(world, history, target, partner, third)
                listed, detail, accepted, companions, paired = answers(world, row_id(world, target), others)
                for action in backfill_decisions.LIVE_FOR:
                    self.assertEqual((action in listed, action in detail), (accepted[action], accepted[action]), action)
                self.assertEqual(companions, paired)
                found[history] = [action for action in backfill_decisions.LIVE_FOR if accepted[action]]
            forgotten(world, receipts, intents)
        return found

    def test_where_a_live_choice_is_offered_after_earlier_decisions_list_detail_and_route_agree(self):
        amb = self.table(ambiguous_world(self), STILL, VIDEO, OTHER)
        self.assertEqual((amb["none"], amb["send_as_is"], amb["companion"], amb["split"], amb["copied"]), (["companion", "split"], ["companion", "split"], [], [], []))
        world = BackfillWorld(self)
        world.run_managed(one_half_each(world), parts=1)
        world.backfill()
        part = self.table(world, "IMG_3002.MOV")
        self.assertEqual((part["none"], part["leave_out"], part["half_alone"], part["copied"]), (["half_alone"], ["half_alone"], [], []))
        conf = self.table(trashed_world(self)[0], STILL, VIDEO)
        self.assertEqual((conf["none"], conf["new_live"], conf["accept_parts"]), (["accept_parts", "new_live"], ["accept_parts", "new_live"], []))


    def test_a_photo_chosen_to_go_alone_is_offered_what_answers_its_own_problem_and_its_partner_is_not_list_detail_and_route_agree(self):
        for build in (alone_split, alone_half, alone_accepted, alone_partner):
            world, names = build(self)
            for name, alone in names.items():
                number = row_id(world, name)
                for action, reason in backfill_decisions.OFFERED_FOR.items():
                    with self.subTest(build=build.__name__, name=name, reason=reason):
                        needing(world, number, reason)
                        listed, detail, accepted = single_answers(world, number)
                        for offered in backfill_decisions.OFFERED_FOR:
                            self.assertEqual((offered in listed, offered in detail), (accepted[offered], accepted[offered]), offered)
                        self.assertEqual([offered for offered in accepted if accepted[offered]], [action] if alone else [])
                        if build is alone_accepted:
                            self.assertTrue(backfill.copied(world.opened, world.google_only_item(name).id))
            self.assertEqual(sent_alone(world), 0)

class RemovalInProgressTests(unittest.TestCase):
    def test_no_live_choice_is_offered_or_taken_while_a_copy_it_would_send_is_being_removed(self):
        world = ambiguous_world(self)
        still_row, video_row, other_row = (row_id(world, name) for name in (STILL, VIDEO, OTHER))
        removing(world, VIDEO)
        world.opened.commit()
        self.assertEqual([found["id"] for found in backfill_decisions.companions_of(world.opened, still_row)], [other_row])
        self.assertEqual(backfill_decisions.live_offers_of(world.opened, [still_row, video_row]), {still_row: ["companion", "split"], video_row: []})
        for choose in (lambda: backfill_decisions.split(world.opened, video_row, None, NOW + 200),
                       lambda: backfill_decisions.companion(world.opened, still_row, video_row, None, NOW + 200)):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "removing a copy|can't be this one's companion"):
                choose()
            world.opened.rollback()
        world, _trashed = trashed_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        removing(world, VIDEO)
        world.opened.commit()
        self.assertEqual(backfill_decisions.live_offers_of(world.opened, [still_row, video_row]), {still_row: [], video_row: []})
        for choose in (backfill_decisions.accept_parts, backfill_decisions.new_live):
            with self.subTest(choose=choose.__name__), self.assertRaisesRegex(backfill_decisions.Conflict, "removing a copy"):
                choose(world.opened, still_row, None, NOW + 200)
            world.opened.rollback()
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision)), 0)
        world.opened.execute(update(DuplicateRemoval).values(state="refused", reason="the records changed"))
        world.opened.commit()
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), ["accept_parts", "new_live"])


def linked_assets(world):
    return [asset.name for asset in world.fake.state.assets if asset.live_video_id is not None]


def ran(world, names, at=NOW + 300):
    for name in names:
        run_requests.queue(world.opened, run_requests.BACKFILL, row_id(world, name), None, NOW + 200)
    world.opened.commit()
    drained(world, at)


class RemovedGuardTests(unittest.TestCase):
    def test_a_photo_its_owner_chose_to_send_alone_stays_alone_whatever_companion_is_recorded_after(self):
        world = ambiguous_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        decided_on(world, still_row, "split")
        world.opened.commit()
        decided_on(world, still_row, "companion", companion_id=video_row)
        decided_on(world, video_row, "companion", companion_id=still_row)
        world.opened.commit()
        self.assertEqual(backfill.live_choices(world.opened, [world.google_only_item(STILL).id])[world.google_only_item(STILL).id], backfill.Choice("split"))
        ran(world, [STILL])
        self.assertEqual((outcome(world, STILL), linked_assets(world), world.opened.scalar(select(func.count()).select_from(ManagedCompound))),
                         (("mapped", None), [], 0))

    def test_a_photo_its_owner_chose_to_send_alone_is_not_held_as_half_of_a_live_photo(self):
        world, _trashed = trashed_world(self)
        backfill_decisions.accept_parts(world.opened, row_id(world, STILL), None, NOW + 200)
        world.opened.commit()
        still = world.google_only_item(STILL)
        self.assertFalse(backfill.takeout_held(world.opened, world.opened.get(Person, still.person_id), still))
        other = ambiguous_world(self)
        video = other.google_only_item(VIDEO)
        self.assertTrue(backfill.takeout_held(other.opened, other.opened.get(Person, video.person_id), video))

    def test_takeout_paths_never_pair_a_photo_its_owner_decided(self):
        def partial():
            world = BackfillWorld(self)
            world.run_managed(one_half_each(world), parts=1)
            world.backfill()
            return world

        for name, build, target, choose in (("companion", lambda: ambiguous_world(self), STILL, None), ("split", lambda: ambiguous_world(self), STILL, backfill_decisions.split),
                                            ("half_alone", partial, "IMG_3002.MOV", backfill_decisions.half_alone)):
            with self.subTest(choice=name):
                world = build()
                if choose is None:
                    backfill_decisions.companion(world.opened, row_id(world, STILL), row_id(world, VIDEO), None, NOW + 200)
                else:
                    choose(world.opened, row_id(world, target), None, NOW + 200)
                world.opened.commit()
                for _ in range(2):
                    person = world.opened.get(Person, world.google_only_item(target).person_id)
                    takeouts = backfill.takeout_sources(world.opened, person)
                    halves = backfill.live_halves(world.opened, person, takeouts, takeouts)
                    decided = set(backfill.live_choices(world.opened, [item.id for item in takeouts]))
                    recorded = backfill_live.recorded(world.opened, person.id, halves, [item.id for item in takeouts])
                    self.assertTrue(decided)
                    self.assertEqual(recorded.pairs.keys() & decided, set())
                    drained(world)

    def test_a_chosen_pair_is_not_sent_while_one_half_is_held_in_another_pair(self):
        world = ambiguous_world(self)
        still, other = world.google_only_item(STILL), world.google_only_item(OTHER)
        backfill_decisions.companion(world.opened, row_id(world, STILL), row_id(world, VIDEO), None, NOW + 200)
        world.opened.execute(delete(RunRequest))
        world.opened.commit()
        held = backfill_live.Pair(still.id, other.id, still.export_id)
        with mock.patch.object(backfill_live, "frozen", return_value=backfill_live.Groups({still.id: held, other.id: held}, {})):
            ran(world, [VIDEO])
        self.assertEqual((linked_assets(world), world.uploads()), ([], []))


def facts(world):
    world.opened.expire_all()
    items = world.opened.execute(select(MediaItem.id, MediaItem.path, MediaItem.sha1, MediaItem.bytes, MediaItem.phash, MediaItem.captured_utc, MediaItem.width,
                                        MediaItem.height).order_by(MediaItem.id)).all()
    dedupe = world.opened.execute(select(DedupeDecision.id, DedupeDecision.takeout_item_id, DedupeDecision.matched_item_id, DedupeDecision.tier,
                                         DedupeDecision.decided_by, DedupeDecision.reversed_at).order_by(DedupeDecision.id)).all()
    people = world.opened.scalars(select(Person).order_by(Person.id)).all()
    removable = {(person.id, item.id): takeout_copies.removable_takeout(world.opened, person, item) is not None
                 for person in people for item in world.opened.scalars(select(MediaItem).order_by(MediaItem.id))}
    return items, dedupe, removable, [takeout_copies.held_back(world.opened, person) for person in people], world.library()


class DeletionSafetyTests(unittest.TestCase):
    def test_no_live_choice_changes_a_fact_a_remover_decides_on(self):
        def companion(world):
            return backfill_decisions.companion(world.opened, row_id(world, STILL), row_id(world, VIDEO), None, NOW + 200)

        def partial():
            world = BackfillWorld(self)
            world.run_managed(one_half_each(world), parts=1)
            world.backfill()
            return world

        cases = (("companion", lambda: ambiguous_world(self), companion), ("split", lambda: ambiguous_world(self),
                                                                           lambda world: backfill_decisions.split(world.opened, row_id(world, STILL), None, NOW + 200)),
                 ("half_alone", partial, lambda world: backfill_decisions.half_alone(world.opened, row_id(world, "IMG_3002.MOV"), None, NOW + 200)),
                 ("accept_parts", lambda: trashed_world(self)[0], lambda world: backfill_decisions.accept_parts(world.opened, row_id(world, STILL), None, NOW + 200)),
                 ("new_live", lambda: trashed_world(self)[0], lambda world: backfill_decisions.new_live(world.opened, row_id(world, STILL), None, NOW + 200)))
        for name, build, choose in cases:
            with self.subTest(choice=name):
                world = build()
                before = facts(world)
                choose(world)
                world.opened.commit()
                self.assertEqual(facts(world), before)
                drained(world)
                self.assertEqual(facts(world), before)

    def test_a_half_left_in_immichs_trash_is_never_removed_as_a_third_copy(self):
        world, _trashed = trashed_world(self)
        backfill_decisions.accept_parts(world.opened, row_id(world, STILL), None, NOW + 200)
        world.opened.commit()
        drained(world)
        video = world.google_only_item(VIDEO)
        person = world.opened.get(Person, video.person_id)
        self.assertEqual(outcome(world, VIDEO), ("declined", None))
        with self.assertRaises(third_copies.Refused) as refused:
            third_copies.mapped_version(world.opened, person, video)
        self.assertEqual(refused.exception.args[0], "not_mapped")

    def test_a_pair_sent_again_as_a_new_live_photo_frees_nothing_until_immich_holds_it_linked(self):
        world, _trashed = trashed_world(self)
        backfill_decisions.new_live(world.opened, row_id(world, STILL), None, NOW + 200)
        world.opened.commit()
        compound = world.opened.scalars(select(ManagedCompound)).one()
        intent = world.opened.get(ManagedImportIntent, compound.intent_id)
        self.assertEqual((compound.hold, compound.committed_at), (None, None))
        for name in (STILL, VIDEO):
            with self.subTest(name=name):
                item = world.google_only_item(name)
                self.assertEqual(retention_gate.receipt_need(world.opened, intent, f"{backfill.SOURCE}{item.id}", item.sha1, item.bytes).reason,
                                 retention_gate.RECEIPT_NOT_COMMITTED)
                self.assertEqual(retention_gate.receipt_need(world.opened, intent, f"{backfill.KEY}{item.id}", item.sha1, item.bytes).reason,
                                 retention_gate.RECEIPT_NOT_COMMITTED)


class AloneChoiceTests(unittest.TestCase):
    def test_a_half_sent_alone_is_not_sent_again_as_a_live_photo_once_its_left_out_partner_comes_back(self):
        world = BackfillWorld(self)
        world.run_managed(live_only, parts=1)
        video = world.google_only_item(VIDEO)
        path = world.root / video.path
        kept = path.read_bytes()
        path.write_bytes(kept + b"x")
        world.backfill()
        self.assertEqual(world.report(), {"changed": [STILL, VIDEO]})
        backfill_decisions.leave_out(world.opened, row_id(world, VIDEO), None, NOW + 150)
        world.opened.commit()
        ran(world, [STILL])
        self.assertEqual((outcome(world, STILL), backfill_decisions.live_offers(world.opened, row_id(world, STILL))), (("exception", "live_partial"), ["half_alone"]))
        backfill_decisions.half_alone(world.opened, row_id(world, STILL), None, NOW + 400)
        world.opened.execute(delete(RunRequest))
        backfill_decisions.undo(world.opened, row_id(world, VIDEO), None, NOW + 410)
        world.opened.commit()
        path.write_bytes(kept)
        ran(world, [VIDEO], NOW + 600)
        self.assertEqual((outcome(world, VIDEO), outcome(world, STILL), world.fake.state.assets), (("exception", "live_partial"), ("exception", "live_partial"), []))
        self.assertEqual(backfill_decisions.live_offers(world.opened, row_id(world, VIDEO)), ["half_alone"])
        ran(world, [STILL], NOW + 800)
        self.assertEqual((outcome(world, STILL), [asset.name for asset in world.fake.state.assets], linked_assets(world)), (("mapped", None), [STILL], []))

    def test_a_companion_whose_other_half_was_then_sent_alone_needs_a_look_and_offers_its_own_half_alone(self):
        world = ambiguous_world(self)
        still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
        backfill_decisions.companion(world.opened, still_row, video_row, None, NOW + 200)
        world.opened.execute(delete(RunRequest))
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id.in_([still_row, video_row])).values(reason="live_partial"))
        world.opened.commit()
        self.assertEqual(backfill_decisions.live_offers_of(world.opened, [still_row, video_row]), {still_row: ["half_alone"], video_row: ["half_alone"]})
        backfill_decisions.half_alone(world.opened, video_row, None, NOW + 300)
        world.opened.execute(delete(RunRequest))
        world.opened.commit()
        run, _ = run_requests.queue(world.opened, run_requests.BACKFILL, still_row, None, NOW + 310)
        world.opened.commit()
        drained(world, NOW + 400)
        self.assertEqual((outcome(world, STILL), world.fake.state.assets), (("exception", "live_partial"), []))
        self.assertEqual(result_of(world.opened, run.id), "Backfill: tried again; it still needs a look.")
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), ["half_alone"])
        ran(world, [VIDEO], NOW + 600)
        self.assertEqual((outcome(world, VIDEO), [asset.name for asset in world.fake.state.assets], linked_assets(world)), (("mapped", None), [VIDEO], []))

    def test_a_half_in_a_pair_held_for_a_conflict_can_have_its_receipt_applied_once_accepted_and_stays_held_until_then(self):
        world, _trashed = trashed_world(self)
        still = world.google_only_item(STILL)
        person = world.opened.get(Person, still.person_id)
        self.assertEqual(world.opened.scalar(select(ManagedCompound.hold)), managed_compound.CONFLICT)
        self.assertTrue(backfill.takeout_held(world.opened, person, still))
        backfill_decisions.accept_parts(world.opened, row_id(world, STILL), None, NOW + 200)
        world.opened.commit()
        self.assertFalse(backfill.takeout_held(world.opened, person, still))


def single_answers(world, number):
    world.opened.expire_all()
    listed = exceptions.backfill_rows(world.opened, [number], NOW + 300)[number]["actions"]
    detail = exceptions.backfill_detail(world.opened, number, NOW + 300)["actions"]
    world.opened.rollback()
    item = world.opened.get(MediaItem, world.opened.get(ManagedBackfillItem, number).item_id)
    seen = backfill_decisions.Seen(item.path, item.sha1, item.bytes, "f" * 40, item.bytes)
    google = xmp.GoogleMetadata.of(item.sidecar_json)
    offset = media.wall_clock_at(media.local_to_utc(datetime(2019, 9, 4, 8, 30, 15), 0), google.lat, google.lon)[1] or 0
    routes = {"send_as_is": lambda: exceptions.send_as_is(world.opened, number, seen, None, NOW + 300),
              "capture_time": lambda: exceptions.capture_time(world.opened, number, offset, "2019-09-04T08:30:15", None, NOW + 300),
              "safe_name": lambda: exceptions.safe_name(world.opened, number, None, NOW + 300)}
    accepted = {}
    for action, choose in routes.items():
        try:
            choose()
            accepted[action] = True
        except backfill_decisions.Conflict:
            accepted[action] = False
        world.opened.rollback()
    return listed, detail, accepted


def needing(world, number, reason):
    world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == number).values(outcome="exception", reason=reason))
    world.opened.commit()


def alone_split(test):
    world = ambiguous_world(test)
    backfill_decisions.split(world.opened, row_id(world, STILL), None, NOW + 200)
    world.opened.execute(delete(RunRequest))
    world.opened.commit()
    return world, {STILL: True, VIDEO: True}


def alone_half(test):
    world = BackfillWorld(test)
    world.run_managed(one_half_each(world), parts=1)
    world.backfill()
    backfill_decisions.half_alone(world.opened, row_id(world, "IMG_3002.MOV"), None, NOW + 200)
    world.opened.execute(delete(RunRequest))
    world.opened.commit()
    return world, {"IMG_3002.MOV": True}


def alone_accepted(test):
    world, _trashed = trashed_world(test)
    backfill_decisions.accept_parts(world.opened, row_id(world, STILL), None, NOW + 200)
    world.opened.execute(delete(RunRequest))
    world.opened.commit()
    return world, {STILL: False, VIDEO: False}


def alone_partner(test):
    world = ambiguous_world(test)
    still_row, video_row = row_id(world, STILL), row_id(world, VIDEO)
    backfill_decisions.companion(world.opened, still_row, video_row, None, NOW + 200)
    world.opened.execute(delete(RunRequest))
    world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id.in_([still_row, video_row])).values(reason="live_partial"))
    world.opened.commit()
    backfill_decisions.half_alone(world.opened, video_row, None, NOW + 300)
    world.opened.execute(delete(RunRequest))
    world.opened.commit()
    return world, {VIDEO: True, STILL: False}


def sent_alone(world):
    return world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision).where(ManagedBackfillDecision.action.in_(list(backfill_decisions.OFFERED_FOR))))


class AloneSinglePhotoTests(unittest.TestCase):
    def test_a_photo_chosen_to_go_alone_whose_copy_is_being_removed_is_not_sent_as_it_is_now(self):
        for build, name in ((alone_split, STILL), (alone_half, "IMG_3002.MOV")):
            with self.subTest(build=build.__name__):
                world, _names = build(self)
                number = row_id(world, name)
                needing(world, number, "changed")
                removing(world, name)
                world.opened.commit()
                listed, detail, accepted = single_answers(world, number)
                self.assertEqual(("send_as_is" in listed, "send_as_is" in detail, accepted["send_as_is"]), (False, False, False))
                item = world.google_only_item(name)
                seen = backfill_decisions.Seen(item.path, item.sha1, item.bytes, "f" * 40, item.bytes)
                with self.assertRaisesRegex(backfill_decisions.Conflict, "removing a copy"):
                    exceptions.send_as_is(world.opened, number, seen, None, NOW + 300)
                world.opened.rollback()
                self.assertEqual(sent_alone(world), 0)

    def test_a_photo_that_changed_after_it_was_split_can_be_sent_as_it_is_now_and_goes_alone(self):
        world, _names = alone_split(self)
        still = world.google_only_item(STILL)
        path = world.root / still.path
        edited = path.read_bytes() + b"edited"
        path.write_bytes(edited)
        ran(world, [STILL])
        self.assertEqual(outcome(world, STILL), ("exception", "changed"))
        number = row_id(world, STILL)
        self.assertIn("send_as_is", exceptions.backfill_rows(world.opened, [number], NOW + 310)[number]["actions"])
        world.opened.rollback()
        seen = exceptions.file_now(world.opened, world.photos, number)
        world.opened.rollback()
        exceptions.send_as_is(world.opened, number, seen, None, NOW + 320)
        world.opened.commit()
        drained(world, NOW + 400)
        self.assertEqual((outcome(world, STILL), [asset.data for asset in world.fake.state.assets if asset.name == STILL], linked_assets(world)),
                         (("mapped", None), [edited], []))
        self.assertEqual(path.read_bytes(), edited)


B_STILL, B_VIDEO, B_OTHER = "IMG_3003.HEIC", "IMG_3003.MOV", "IMG_3003.MP4"


def two_groups(builder):
    ambiguous(builder)
    builder.live_photo("IMG_3003", part=0)
    builder.video(B_OTHER)


def names_of(found):
    return sorted(str(companion["name"]) for companion in found)


class OneGroupTests(unittest.TestCase):
    def test_send_separately_and_the_companions_stay_within_the_photos_own_group_in_a_shared_year_folder(self):
        world = BackfillWorld(self)
        world.run_managed(two_groups, parts=1)
        world.backfill()
        self.assertEqual(world.report(), {"live_ambiguous": [STILL, VIDEO, OTHER, B_STILL, B_VIDEO, B_OTHER]})
        folders = {str(PurePosixPath(source).parent) for source in world.opened.scalars(select(DedupeDecision.source_path).where(DedupeDecision.source_path.is_not(None)))}
        self.assertEqual(len(folders), 1)
        rows = {name: row_id(world, name) for name in (STILL, VIDEO, OTHER, B_STILL, B_VIDEO, B_OTHER)}
        for asked, expected in ((STILL, [VIDEO, OTHER]), (VIDEO, [STILL]), (B_STILL, [B_VIDEO, B_OTHER]), (B_OTHER, [B_STILL])):
            with self.subTest(asked=asked):
                self.assertEqual(names_of(backfill_decisions.companions_of(world.opened, rows[asked])), sorted(expected))
                self.assertEqual(names_of(exceptions.backfill_detail(world.opened, rows[asked], NOW + 300)["backfill"]["companions"]), sorted(expected))
                world.opened.rollback()
        for other in (B_VIDEO, B_OTHER):
            with self.subTest(other=other), self.assertRaisesRegex(backfill_decisions.Conflict, "can't be this one's companion"):
                exceptions.companion(world.opened, rows[STILL], rows[other], None, NOW + 300)
            world.opened.rollback()
        exceptions.split(world.opened, rows[STILL], None, NOW + 300)
        world.opened.commit()
        decided = set(world.opened.scalars(select(ManagedBackfillDecision.backfill_item_id)))
        queued = set(world.opened.scalars(select(RunRequest.item_id)))
        self.assertEqual((decided, queued), ({rows[STILL], rows[VIDEO], rows[OTHER]}, {rows[STILL], rows[VIDEO], rows[OTHER]}))
        listed = exceptions.backfill_rows(world.opened, [rows[name] for name in (B_STILL, B_VIDEO, B_OTHER)], NOW + 310)
        for name in (B_STILL, B_VIDEO, B_OTHER):
            with self.subTest(name=name):
                self.assertEqual(listed[rows[name]]["actions"][:2], ["companion", "split"])
                self.assertEqual(exceptions.backfill_detail(world.opened, rows[name], NOW + 310)["actions"][:2], ["companion", "split"])
                world.opened.rollback()
        self.assertEqual(names_of(backfill_decisions.companions_of(world.opened, rows[B_STILL])), [B_VIDEO, B_OTHER])
        exceptions.companion(world.opened, rows[B_STILL], rows[B_VIDEO], None, NOW + 320)
        world.opened.commit()
        self.assertEqual(backfill.live_choices(world.opened, [world.google_only_item(B_STILL).id]),
                         {world.google_only_item(B_STILL).id: backfill.Choice("companion", world.google_only_item(B_VIDEO).id)})


class NewLiveAtRunTests(unittest.TestCase):
    def held_again(self, world, still_row, before, uploads, kept):
        self.assertEqual((world.report(), len(world.uploads()), world.library()), ({"compound_conflict": [STILL, VIDEO]}, uploads, before))
        self.assertEqual(world.opened.scalar(select(ManagedCompound.hold)), managed_compound.CONFLICT)
        self.assertEqual([method for method, _ in immich_writes(world) if method != "POST"], [])
        self.assertEqual(sorted((asset.name, asset.trashed) for asset in world.fake.state.assets), kept)
        self.assertEqual(linked_assets(world), [])
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), ["accept_parts", "new_live"])

    def test_a_new_live_photo_stays_held_when_its_trashed_half_is_restored_before_the_run(self):
        world, trashed = trashed_world(self)
        still_row = row_id(world, STILL)
        before, uploads = world.library(), len(world.uploads())
        kept = [*((asset.name, asset.trashed) for asset in world.fake.state.assets if asset is not trashed), (trashed.name, False)]
        backfill_decisions.new_live(world.opened, still_row, None, NOW + 200)
        world.opened.commit()
        trashed.trashed = False
        drained(world)
        self.held_again(world, still_row, before, uploads, sorted(kept))

    def test_a_new_live_photo_stays_held_when_immich_gains_a_copy_of_a_half_before_the_run(self):
        world, trashed = trashed_world(self)
        world.fake.state.assets.remove(trashed)
        still_row = row_id(world, STILL)
        before, uploads = world.library(), len(world.uploads())
        backfill_decisions.new_live(world.opened, still_row, None, NOW + 200)
        world.opened.commit()
        gained = FakeAsset(str(uuid.uuid4()), OWNER, world.data(world.google_only_item(VIDEO)), kind="VIDEO")
        world.fake.add_asset(gained)
        kept = sorted((asset.name, asset.trashed) for asset in world.fake.state.assets)
        drained(world)
        self.held_again(world, still_row, before, uploads, kept)


def chosen_during_the_check(world, choose):
    asked = managed_upload.matches

    def check(reader, sha1s):
        found = asked(reader, sha1s)
        choose()
        world.opened.commit()
        return found
    return mock.patch.object(managed_upload, "matches", side_effect=check)


class NewLiveDuringSinglesTests(unittest.TestCase):
    def held(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        kept = FakeAsset(str(uuid.uuid4()), OWNER, world.data(world.google_only_item(VIDEO)), kind="VIDEO")
        world.fake.add_asset(kept)
        with mock.patch.object(backfill.Backfill, "conflict_alone", return_value=managed_compound.CONFLICT):
            world.backfill()
        self.assertEqual(world.report(), {"compound_conflict": [STILL, VIDEO]})
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.reason == managed_compound.CONFLICT).values(receipt_id=None))
        world.opened.commit()
        return world, row_id(world, STILL), kept

    def singles(self, world):
        return world.opened.scalar(select(func.count()).select_from(ManagedImportReceipt).where(ManagedImportReceipt.resource_key.like(f"{backfill.KEY}%")))

    def sent(self, world, kept):
        return [(asset.name, asset.live_video_id) for asset in world.fake.state.assets if asset is not kept]

    def test_a_new_live_photo_chosen_while_the_run_checks_the_held_pair_for_singles_sends_neither_half_alone(self):
        world, still_row, kept = self.held()
        before, uploads = world.library(), len(world.uploads())
        with chosen_during_the_check(world, lambda: backfill_decisions.new_live(world.opened, still_row, None, NOW + 250)):
            world.backfill(at=NOW + 300)
        world.opened.expire_all()
        self.assertEqual((world.report(), len(world.uploads()), self.sent(world, kept), self.singles(world)), ({"compound_conflict": [STILL, VIDEO]}, uploads, [], 0))
        self.assertEqual((world.library(), [method for method, _ in immich_writes(world) if method != "POST"]), (before, []))
        self.assertTrue(backfill.new_live_chosen(world.opened, [world.google_only_item(STILL).id, world.google_only_item(VIDEO).id]))
        drained(world, NOW + 400)
        self.assertEqual((world.report(), len(world.uploads()), self.sent(world, kept), self.singles(world)), ({"compound_conflict": [STILL, VIDEO]}, uploads, [], 0))
        self.assertEqual(world.opened.scalar(select(ManagedCompound.hold)), managed_compound.CONFLICT)
        self.assertEqual(backfill_decisions.live_offers(world.opened, still_row), ["accept_parts", "new_live"])

    def test_a_new_live_photo_chosen_after_a_half_got_its_receipt_sends_that_half_neither(self):
        world, still_row, kept = self.held()
        before, uploads = world.library(), len(world.uploads())
        made = backfill.Backfill.receipt

        def receipt(run, intent, item, handle):
            found = made(run, intent, item, handle)
            if not backfill.new_live_chosen(world.opened, [item.id]):
                backfill_decisions.new_live(world.opened, still_row, None, NOW + 250)
                world.opened.commit()
            return found
        with mock.patch.object(backfill.Backfill, "receipt", receipt):
            world.backfill(at=NOW + 300)
        world.opened.expire_all()
        self.assertEqual((world.report(), len(world.uploads()), self.sent(world, kept), world.library()), ({"compound_conflict": [STILL, VIDEO]}, uploads, [], before))
        drained(world, NOW + 400)
        self.assertEqual((world.report(), len(world.uploads()), self.sent(world, kept), world.library()), ({"compound_conflict": [STILL, VIDEO]}, uploads, [], before))
        self.assertEqual(world.opened.scalar(select(ManagedCompound.hold)), managed_compound.CONFLICT)

    def test_accepting_immichs_parts_after_a_new_live_photo_still_sends_the_halves_alone(self):
        world, still_row, kept = self.held()
        before = world.library()
        with chosen_during_the_check(world, lambda: backfill_decisions.new_live(world.opened, still_row, None, NOW + 250)):
            world.backfill(at=NOW + 300)
        world.opened.execute(delete(RunRequest))
        world.opened.commit()
        backfill_decisions.accept_parts(world.opened, still_row, None, NOW + 350)
        world.opened.commit()
        drained(world, NOW + 400)
        self.assertEqual((outcome(world, STILL), self.sent(world, kept), world.library()), (("mapped", None), [(STILL, None)], before))

    def test_immichs_parts_accepted_after_a_new_live_photo_while_the_run_checks_the_pair_are_sent_alone_in_that_run(self):
        world, still_row, kept = self.held()
        before = world.library()

        def both():
            backfill_decisions.new_live(world.opened, still_row, None, NOW + 250)
            world.opened.execute(delete(RunRequest))
            backfill_decisions.accept_parts(world.opened, still_row, None, NOW + 260)
        with chosen_during_the_check(world, both):
            world.backfill(at=NOW + 300)
        self.assertEqual((outcome(world, STILL), self.sent(world, kept), world.library()), (("mapped", None), [(STILL, None)], before))

    def test_a_held_pair_nobody_chose_for_is_still_sent_as_singles(self):
        world, _still_row, kept = self.held()
        before = world.library()
        world.backfill(at=NOW + 300)
        self.assertEqual((outcome(world, STILL), self.sent(world, kept), world.library()), (("mapped", None), [(STILL, None)], before))
