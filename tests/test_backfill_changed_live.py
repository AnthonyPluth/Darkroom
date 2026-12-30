import unittest
import uuid
from unittest import mock

from sqlalchemy import func, select, update

from darkroom.domain import backfill, backfill_decisions, exceptions, managed_compound, run_requests, takeout_copies
from darkroom.providers import exiftool
from darkroom.storage.models import (Event, ManagedBackfillDecision, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedImportReceipt, MediaItem,
                                     PixelCopy, RunRequest)
from tests.fakes.immich import FakeAsset
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.shared import writers_during
from tests.test_backfill import MP4_STILL, MP4_VIDEO, NO_PAUSE, OWNER, BackfillWorld, live_only, motion_same_mp4, sha1, single_photo
from tests.test_backfill_actions import asked_for, immich_writes, row_of
from tests.test_backfill_last_safety import removal_of, third_copy
from tests.test_backfill_live_choices import ambiguous, linked_assets, may_be_sent, statements
from tests.test_moved_photos import move
from tests.test_run_now import result_of, runner

STILL, VIDEO = "IMG_3001.HEIC", "IMG_3001.MOV"
BOTH = (STILL, VIDEO)
SEND = "send_as_is"
CHECK = ("POST", "/api/assets/bulk-upload-check")


def several(builder):
    for number in range(3001, 3005):
        builder.live_photo(f"IMG_{number}", part=0, video_sidecar=False)


def beside(builder):
    live_only(builder)
    single_photo(builder)


def path_of(world, name):
    return world.root / world.google_only_item(name).path


def edit(world, *names, more=b"edited"):
    for name in names:
        path = path_of(world, name)
        path.write_bytes(path.read_bytes() + more)


def row_id(world, name):
    return row_of(world, world.google_only_item(name).id).id


def outcomes(world, names=BOTH):
    return [(row.outcome, row.reason) for row in (row_of(world, world.google_only_item(name).id) for name in names)]


def changed_pair(test, names=(STILL,), frozen=False, build=live_only, pair=BOTH):
    world = BackfillWorld.ran(test, build, 1)[0]
    if frozen:
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == CHECK else None
        world.backfill()
        world.fake.state.intercept = None
        test.assertEqual((world.report(), world.count(ManagedCompound)), ({"pending": sorted(pair)}, 1))
    edit(world, *names)
    world.backfill(at=NOW + 150)
    test.assertEqual((world.report(), world.uploads()), ({"changed": sorted(pair)}, []))
    return world


def actions(world, name, at=NOW + 190):
    number = row_id(world, name)
    listed = exceptions.backfill_rows(world.opened, [number], at)[number]["actions"]
    detail = exceptions.backfill_detail(world.opened, number, at)["actions"]
    world.opened.rollback()
    return listed, detail


def offers(world, names=BOTH, at=NOW + 190):
    return {SEND in found for name in names for found in actions(world, name, at)}


def read(world, name):
    seen = exceptions.file_now(world.opened, world.photos, row_id(world, name))
    world.opened.rollback()
    return seen


def press(world, name, at=NOW + 200, seen=None):
    seen = read(world, name) if seen is None else seen
    sent = exceptions.send_as_is(world.opened, row_id(world, name), seen, None, at)
    world.opened.commit()
    return sent


def drained(world, at=NOW + 300, **more):
    runner(world, at=at, backfill_tools=NO_PAUSE, **more).drain(world.opened)
    world.opened.expire_all()


def recorded(world):
    world.opened.expire_all()
    return (world.count(ManagedBackfillDecision), world.count(RunRequest), world.opened.execute(select(MediaItem.path, MediaItem.sha1, MediaItem.bytes).order_by(MediaItem.id)).all(),
            world.opened.execute(select(ManagedImportReceipt.id, ManagedImportReceipt.source_sha1, ManagedImportReceipt.state).order_by(ManagedImportReceipt.id)).all(),
            world.opened.execute(select(ManagedCompound.id, ManagedCompound.hold, ManagedCompound.frozen_at)).all())


def refuses(test, world, text, names=BOTH, seen=None):
    before = recorded(world), world.library()
    for name in names:
        with test.subTest(pressed=name):
            with test.assertRaises(backfill_decisions.Conflict) as refused:
                press(world, name, seen=None if seen is None else seen[name])
            world.opened.rollback()
            test.assertEqual(refused.exception.args, (text,))
    test.assertEqual((recorded(world), world.library()), before)


def one_live_photo(world, still, video):
    found = {asset.kind: asset for asset in world.fake.state.assets}
    return (len(world.fake.state.assets), found["IMAGE"].data == still, found["VIDEO"].data == video, found["IMAGE"].live_video_id == found["VIDEO"].id,
            found["VIDEO"].visibility, found["IMAGE"].live_video_id is not None and found["VIDEO"].live_video_id is None)


ONE_LIVE_PHOTO = (2, True, True, True, "hidden", True)


class SentTogetherTests(unittest.TestCase):
    def test_whichever_half_changed_and_whichever_row_is_pressed_both_go_as_one_linked_live_photo(self):
        for frozen in (False, True):
            for changed in ((STILL,), (VIDEO,), BOTH):
                for pressed in BOTH:
                    with self.subTest(frozen=frozen, changed=changed, pressed=pressed):
                        world = changed_pair(self, changed, frozen)
                        rest = ["check_again"] if frozen else ["check_again", "leave_out"]
                        for name in BOTH:
                            self.assertEqual(actions(world, name), ([SEND, *rest], [SEND, *rest]))
                        before, old = world.library(), {name: world.google_only_item(name).sha1 for name in BOTH}
                        still, video = (path_of(world, name).read_bytes() for name in BOTH)
                        sent = press(world, pressed)
                        self.assertEqual((sent["exception"]["id"], sent["run"]["item_id"]), (row_id(world, pressed),) * 2)
                        self.assertEqual((offers(world), world.count(RunRequest)), ({False}, 1))
                        drained(world)
                        self.assertEqual((outcomes(world), world.report()), ([("mapped", None)] * 2, {}))
                        self.assertEqual((one_live_photo(world, still, video), len(world.uploads())), (ONE_LIVE_PHOTO, 2))
                        self.assertEqual(result_of(world.opened, sent["run"]["id"]), "Backfill: Immich holds it now.")
                        self.assertEqual([method for method, _ in immich_writes(world) if method != "POST"], [])
                        self.assertEqual(world.library(), before)
                        self.assertFalse(any(exceptions.listed(world.opened, "backfill", row_id(world, name)) for name in BOTH))
                        now = {STILL: sha1(still), VIDEO: sha1(video)}
                        self.assertEqual({name: world.google_only_item(name).sha1 for name in BOTH}, now)
                        for name in BOTH:
                            decision, = backfill_decisions.of_item(world.opened, row_id(world, name))
                            self.assertEqual((decision.action, decision.prior_reason, decision.prior_sha1, decision.sha1, decision.bytes, decision.decided_at),
                                             (SEND, "changed", old[name], now[name], path_of(world, name).stat().st_size, NOW + 200))
                        subjects = world.opened.scalars(select(Event.subject).where(Event.type == backfill_decisions.SENT_EVENT)).all()
                        self.assertEqual(sorted(subjects), sorted(f"backfill {row_id(world, name)}" for name in changed))

    def test_a_pair_its_owner_joined_goes_as_one_live_photo_too(self):
        world = BackfillWorld.ran(self, ambiguous, 1)[0]
        world.backfill()
        backfill_decisions.companion(world.opened, row_id(world, STILL), row_id(world, VIDEO), None, NOW + 110)
        world.opened.commit()
        edit(world, STILL)
        drained(world, at=NOW + 150)
        self.assertEqual((outcomes(world), offers(world)), ([("exception", "changed")] * 2, {True}))
        still, video = (path_of(world, name).read_bytes() for name in BOTH)
        press(world, VIDEO)
        drained(world)
        self.assertEqual((outcomes(world), one_live_photo(world, still, video)), ([("mapped", None)] * 2, ONE_LIVE_PHOTO))

    def test_only_the_changed_halfs_pixel_copy_takes_the_new_bytes(self):
        world = changed_pair(self, (STILL,))
        old = {name: world.google_only_item(name).sha1 for name in BOTH}
        for name in BOTH:
            item = world.google_only_item(name)
            world.opened.add(PixelCopy(pixel_id=world.pixel, item_id=item.id, person_id=item.person_id, state="queued", sha1=item.sha1, bytes=item.bytes, queued_at=NOW))
        world.opened.commit()
        press(world, VIDEO)
        world.opened.expire_all()
        copies = dict(world.opened.execute(select(PixelCopy.item_id, PixelCopy.sha1)).all())
        self.assertEqual({name: copies[world.google_only_item(name).id] for name in BOTH}, {STILL: sha1(path_of(world, STILL).read_bytes()), VIDEO: old[VIDEO]})

    def test_neither_half_is_taken_for_a_losing_copy_after_the_choice(self):
        world = changed_pair(self, (STILL,))
        press(world, STILL)
        self.assertEqual([takeout_copies.removable_takeout(world.opened, world.jo(), world.google_only_item(name)) for name in BOTH], [None, None])

    def test_a_run_that_ended_early_leaves_the_choice_standing_on_both_rows_and_check_again_on_either_sends_the_pair(self):
        for again in BOTH:
            with self.subTest(again=again):
                world = changed_pair(self, (VIDEO,), frozen=True)
                press(world, STILL)
                drained(world, share_problem=lambda opened: "moved")
                self.assertEqual((outcomes(world), offers(world)), ([("exception", "changed")] * 2, {False}))
                refuses(self, world, backfill_decisions.CHOSEN)
                exceptions.ask(world.opened, "backfill", row_id(world, again), None, NOW + 320)
                world.opened.commit()
                still, video = (path_of(world, name).read_bytes() for name in BOTH)
                drained(world, at=NOW + 330)
                self.assertEqual((outcomes(world), one_live_photo(world, still, video)), ([("mapped", None)] * 2, ONE_LIVE_PHOTO))

    def test_a_pair_immich_could_not_take_yet_is_sent_by_a_later_run_with_the_chosen_bytes(self):
        world = changed_pair(self, (STILL,), frozen=True)
        press(world, STILL)
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == CHECK else None
        drained(world)
        self.assertEqual((outcomes(world), world.uploads()), ([("exception", "pending")] * 2, []))
        world.fake.state.intercept = None
        still, video = (path_of(world, name).read_bytes() for name in BOTH)
        world.backfill(at=NOW + 400)
        self.assertEqual((outcomes(world), one_live_photo(world, still, video)), ([("mapped", None)] * 2, ONE_LIVE_PHOTO))

    def test_what_is_recorded_and_logged_names_no_file(self):
        world = changed_pair(self, BOTH, frozen=True)
        with no_leaks(self, STILL, VIDEO, "IMG_3001"):
            press(world, STILL)
            drained(world)
        details = world.opened.scalars(select(Event.detail).where(Event.type == backfill_decisions.SENT_EVENT)).all()
        self.assertEqual((len(details), [text for text in details if "IMG_3001" in text]), (2, []))

    def test_the_files_are_read_while_another_writer_gets_through(self):
        world = changed_pair(self, BOTH)
        with writers_during(self, world.engine, backfill, "sha1_of") as hashed, writers_during(self, world.engine, exiftool, "read") as tagged:
            read(world, STILL)
        self.assertEqual((set(hashed), set(tagged)), ({"committed"}, {"committed"}))


class ChangedAgainTests(unittest.TestCase):
    def test_a_half_that_changes_between_the_press_and_the_run_holds_both_again_and_sends_nothing_until_the_owner_chooses_again(self):
        for frozen in (False, True):
            for later in BOTH:
                with self.subTest(frozen=frozen, later=later):
                    world = changed_pair(self, (STILL,), frozen)
                    press(world, STILL)
                    edit(world, later, more=b"edited again")
                    drained(world)
                    self.assertEqual((outcomes(world), world.uploads(), world.fake.state.assets), ([("exception", "changed")] * 2, [], []))
                    self.assertEqual(offers(world, at=NOW + 310), {True})
                    world.backfill(at=NOW + 320)
                    self.assertEqual((outcomes(world), world.uploads()), ([("exception", "changed")] * 2, []))
                    still, video = (path_of(world, name).read_bytes() for name in BOTH)
                    press(world, VIDEO, at=NOW + 330)
                    drained(world, at=NOW + 400)
                    self.assertEqual((outcomes(world), one_live_photo(world, still, video)), ([("mapped", None)] * 2, ONE_LIVE_PHOTO))
                    chain = backfill_decisions.of_item(world.opened, row_id(world, later))
                    self.assertEqual((len(chain), chain[0].sha1, chain[1].sha1), (2, chain[1].prior_sha1, sha1(still if later == STILL else video)))

    def test_a_half_put_back_after_the_press_is_sent_by_check_again_with_the_bytes_on_record(self):
        world = changed_pair(self, (STILL,), frozen=True)
        press(world, STILL)
        video = path_of(world, VIDEO).read_bytes()
        edit(world, VIDEO)
        drained(world)
        path_of(world, VIDEO).write_bytes(video)
        refuses(self, world, backfill_decisions.SAME)
        exceptions.ask(world.opened, "backfill", row_id(world, VIDEO), None, NOW + 320)
        world.opened.commit()
        drained(world, at=NOW + 330)
        self.assertEqual((outcomes(world), one_live_photo(world, path_of(world, STILL).read_bytes(), video)), ([("mapped", None)] * 2, ONE_LIVE_PHOTO))

    def test_a_record_that_moves_while_the_files_are_read_is_refused(self):
        def rerecorded(world):
            world.opened.execute(update(MediaItem).where(MediaItem.id == world.google_only_item(VIDEO).id).values(sha1="c" * 40))

        def split_off(world):
            world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id(world, VIDEO)).values(reason="missing"))

        for change, text in ((rerecorded, backfill_decisions.MOVED), (split_off, backfill_decisions.LIVE)):
            with self.subTest(change=change.__name__):
                world = changed_pair(self, (STILL,))
                seen = read(world, STILL)
                change(world)
                world.opened.commit()
                refuses(self, world, text, (STILL,), {STILL: seen})


class NeverSplitTests(unittest.TestCase):
    def held_elsewhere(self, world, **more):
        still, video = (world.google_only_item(name) for name in BOTH)
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video), kind="VIDEO", exif=world.extracted(video, still), **more)
        world.fake.add_asset(asset)
        return asset

    def test_a_pair_immich_holds_a_half_of_waits_for_its_owner_instead_of_going_as_two_photos(self):
        for frozen in (False, True):
            with self.subTest(frozen=frozen):
                world = changed_pair(self, (STILL,), frozen)
                self.held_elsewhere(world)
                press(world, STILL)
                drained(world)
                self.assertEqual((outcomes(world), world.uploads()), ([("exception", "compound_conflict")] * 2, []))
                for name in BOTH:
                    self.assertEqual(actions(world, name, NOW + 310), (["accept_parts", "new_live", "check_again"],) * 2)
                self.assertEqual((world.backfill(at=NOW + 400).handled, world.uploads()), (0, []))
                exceptions.ask(world.opened, "backfill", row_id(world, STILL), None, NOW + 410)
                world.opened.commit()
                drained(world, at=NOW + 420)
                self.assertEqual((outcomes(world), world.uploads(), len(world.fake.state.assets)), ([("exception", "compound_conflict")] * 2, [], 1))

    def test_accepting_immichs_parts_still_sends_the_other_half_alone(self):
        world = changed_pair(self, (STILL,))
        self.held_elsewhere(world)
        press(world, STILL)
        drained(world)
        exceptions.accept_parts(world.opened, row_id(world, STILL), None, NOW + 310)
        world.opened.commit()
        drained(world, at=NOW + 400)
        self.assertEqual((outcomes(world), linked_assets(world), len(world.uploads())), ([("mapped", None)] * 2, [], 1))

    def test_a_half_in_immichs_trash_leaves_the_pair_out_as_it_does_for_any_other(self):
        world = changed_pair(self, (STILL,))
        asset = self.held_elsewhere(world, trashed=True)
        press(world, STILL)
        drained(world)
        self.assertEqual((outcomes(world), world.uploads(), asset.trashed), ([("declined", None)] * 2, [], True))


class RefusedTests(unittest.TestCase):
    def test_a_pair_that_may_be_in_immich_already_is_not_offered_and_refused(self):
        def receipt(**values):
            return lambda world, name: world.opened.execute(
                update(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.SOURCE}{world.google_only_item(name).id}").values(**values))

        def committed(world, _name):
            world.opened.execute(update(ManagedCompound).values(committed_at=NOW + 160))

        ways = {"tried": receipt(send_attempts=1), "leased": receipt(send_lease_until=NOW + 9000), "unsure": receipt(state="outcome_unknown"),
                "returned": receipt(state="returned", asset_id="made-up-asset", upload_outcome="created"),
                "single": may_be_sent, "committed": committed}
        for way, change in ways.items():
            for name in BOTH:
                with self.subTest(way=way, name=name):
                    world = changed_pair(self, (STILL,), frozen=True)
                    seen = {pressed: read(world, pressed) for pressed in BOTH}
                    change(world, name)
                    world.opened.commit()
                    self.assertEqual(offers(world), {False})
                    refuses(self, world, backfill_decisions.MAY_BE_SENT)
                    refuses(self, world, backfill_decisions.MAY_BE_SENT, seen=seen)

    def test_a_copy_being_removed_or_a_run_in_progress_on_either_half_is_not_offered_and_refused(self):
        def duplicate(world, name):
            removal_of(world, world.google_only_item(name))

        def third(world, name):
            third_copy(world, world.google_only_item(name))

        def running(world, name):
            run_requests.queue(world.opened, run_requests.BACKFILL, row_id(world, name), None, NOW + 180)

        for change, text in ((duplicate, backfill_decisions.REMOVING), (third, backfill_decisions.REMOVING), (running, backfill_decisions.RUNNING)):
            for name in BOTH:
                with self.subTest(change=change.__name__, name=name):
                    world = changed_pair(self, (STILL,))
                    seen = {pressed: read(world, pressed) for pressed in BOTH}
                    change(world, name)
                    world.opened.commit()
                    refuses(self, world, text)
                    refuses(self, world, text, seen=seen)
                    self.assertEqual(offers(world), {False})

    def test_a_half_whose_partner_is_not_changed_too_stays_as_it_was(self):
        def of_partner(**values):
            return lambda world: world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id(world, VIDEO)).values(**values))

        ways = {"left_out": lambda world: backfill_decisions.leave_out(world.opened, row_id(world, VIDEO), None, NOW + 160),
                "other_reason": of_partner(reason="missing"), "partial": of_partner(reason="live_partial"), "motion": of_partner(motion="differs"),
                "moved": lambda world: move(world, world.google_only_item(VIDEO).sha1)}
        for way, change in ways.items():
            with self.subTest(way=way):
                world = changed_pair(self, (STILL,))
                change(world)
                world.opened.commit()
                self.assertEqual(actions(world, STILL), (["check_again", "leave_out"],) * 2)
                refuses(self, world, backfill_decisions.LIVE, (STILL,))

    def test_a_pair_that_is_not_the_only_one_its_paths_give_stays_as_it_was(self):
        world = BackfillWorld.ran(self, ambiguous, 1)[0]
        edit(world, STILL)
        world.backfill()
        world.opened.execute(update(ManagedBackfillItem).values(reason="changed"))
        world.opened.commit()
        self.assertEqual(offers(world), {False})
        refuses(self, world, backfill_decisions.LIVE, (STILL,))

    def test_a_pair_held_for_another_reason_when_it_was_frozen_stays_as_it_was(self):
        world = changed_pair(self, (STILL,), frozen=True)
        world.opened.execute(update(ManagedCompound).values(hold=managed_compound.CONFLICT))
        world.opened.commit()
        self.assertEqual(offers(world), {False})
        refuses(self, world, backfill_decisions.MAY_BE_SENT, (STILL,))

    def test_a_missing_linked_or_empty_half_is_refused_whichever_row_is_pressed(self):
        def gone(path):
            path.unlink()

        def linked(path):
            path.rename(path.with_suffix(".aside"))
            path.symlink_to(path.with_suffix(".aside"))

        def folder(path):
            path.unlink()
            path.mkdir()

        def empty(path):
            path.write_bytes(b"")

        for change, text in ((gone, backfill_decisions.HALF_GONE), (linked, backfill_decisions.HALF_GONE), (folder, backfill_decisions.HALF_GONE),
                             (empty, backfill_decisions.HALF_EMPTY)):
            for name in BOTH:
                with self.subTest(change=change.__name__, name=name):
                    world = changed_pair(self, (STILL,))
                    change(path_of(world, name))
                    refuses(self, world, text)

    def test_a_half_exiftool_does_not_read_as_a_photo_and_a_video_is_refused(self):
        world = changed_pair(self, (STILL,))
        kept = {name: path_of(world, name).read_bytes() for name in BOTH}
        for name, data in ((STILL, b"made-up words"), (VIDEO, b"made-up words"), (STILL, kept[VIDEO]), (VIDEO, kept[STILL])):
            with self.subTest(name=name, swapped=data in kept.values()):
                for other in BOTH:
                    path_of(world, other).write_bytes(kept[other])
                path_of(world, name).write_bytes(data)
                refuses(self, world, backfill_decisions.HALF_UNREADABLE)
        for raised in (exiftool.Unreadable("made up"), exiftool.Missing("made up")):
            with self.subTest(raised=type(raised).__name__), mock.patch.object(exiftool, "read", side_effect=raised):
                refuses(self, world, backfill_decisions.HALF_UNREADABLE)

    def test_a_still_that_holds_a_motion_video_of_its_own_is_refused(self):
        world = changed_pair(self, (MP4_STILL,), build=motion_same_mp4, pair=(MP4_STILL, MP4_VIDEO))
        refuses(self, world, backfill_decisions.OWN_MOTION, (MP4_STILL, MP4_VIDEO))
        self.assertEqual(world.uploads(), [])

    def test_the_run_sends_nothing_when_the_frozen_pair_was_tried_after_the_press_or_no_choice_names_its_new_bytes(self):
        def tried(world):
            world.opened.execute(update(ManagedImportReceipt).values(send_attempts=1))

        def undecided(world):
            world.opened.execute(update(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_id(world, STILL)).values(sha1="d" * 40))

        for change in (tried, undecided):
            with self.subTest(change=change.__name__):
                world = changed_pair(self, (STILL,), frozen=True)
                frozen = recorded(world)[3:]
                press(world, STILL)
                change(world)
                world.opened.commit()
                drained(world)
                self.assertEqual((outcomes(world), world.uploads(), recorded(world)[3:]), ([("exception", "changed")] * 2, [], frozen))


class FrozenAgainTests(unittest.TestCase):
    def test_the_frozen_pair_keeps_its_rows_and_takes_the_chosen_bytes(self):
        world = changed_pair(self, (STILL,), frozen=True)
        member = select(ManagedCompoundMember.id, ManagedCompoundMember.role, ManagedCompoundMember.source_sha1).order_by(ManagedCompoundMember.id)
        before, receipts = world.opened.execute(member).all(), world.opened.scalars(select(ManagedImportReceipt.id).order_by(ManagedImportReceipt.id)).all()
        press(world, STILL)
        self.assertEqual(world.opened.execute(member).all(), before)
        drained(world)
        after = world.opened.execute(member).all()
        now = {"live_still": sha1(path_of(world, STILL).read_bytes()), "live_video": sha1(path_of(world, VIDEO).read_bytes())}
        self.assertEqual([(number, role) for number, role, _ in after], [(number, role) for number, role, _ in before])
        self.assertEqual({role: digest for _, role, digest in after}, now)
        rows = world.opened.scalars(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id)).all()
        self.assertEqual(([row.id for row in rows], {row.source_sha1 for row in rows}, {row.state for row in rows}), (receipts, set(now.values()), {"committed"}))


class ReadTogetherTests(unittest.TestCase):
    def test_a_longer_list_of_changed_live_photos_asks_the_database_no_more_often(self):
        world = BackfillWorld.ran(self, several, 1)[0]
        edit(world, *(f"IMG_{number}.HEIC" for number in range(3001, 3005)))
        world.backfill()
        numbers = list(world.opened.scalars(select(ManagedBackfillItem.id).where(ManagedBackfillItem.reason == "changed").order_by(ManagedBackfillItem.id)))
        self.assertEqual(len(numbers), 8)
        few, asked = statements(world, lambda: exceptions.backfill_rows(world.opened, numbers[:2], NOW + 190))
        every, more = statements(world, lambda: exceptions.backfill_rows(world.opened, numbers, NOW + 190))
        self.assertEqual(({SEND in row["actions"] for row in (*few.values(), *every.values())}, more), ({True}, asked))


class SinglesStayAsTheyWereTests(unittest.TestCase):
    def test_a_changed_single_beside_a_changed_live_photo_goes_alone(self):
        world = BackfillWorld.ran(self, beside, 1)[0]
        edit(world, STILL, "IMG_5001.JPG")
        world.backfill()
        self.assertEqual(offers(world, (*BOTH, "IMG_5001.JPG")), {True})
        press(world, "IMG_5001.JPG")
        self.assertEqual(offers(world), {True})
        drained(world)
        self.assertEqual((outcomes(world, ("IMG_5001.JPG",)), outcomes(world), linked_assets(world), len(world.uploads())),
                         ([("mapped", None)], [("exception", "changed")] * 2, [], 1))
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision)), 1)
        self.assertEqual(len(asked_for(world, row_id(world, "IMG_5001.JPG"))), 1)


if __name__ == "__main__":
    unittest.main()
