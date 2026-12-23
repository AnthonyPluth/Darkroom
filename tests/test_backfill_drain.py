import inspect
import tempfile
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import select, update

from darkroom.domain import backfill, immich_reconcile, managed_metadata, managed_upload, run_requests
from darkroom.providers import immich
from darkroom.server import jobs
from darkroom.storage.models import Export, ManagedAssetVersion, ManagedBackfillItem, ManagedImportReceipt, MediaItem
from tests.privacy import no_leaks
from tests.shared import own_database, settings_from
from tests.import_world import NOW
from tests.test_backfill import NO_PAUSE, BackfillWorld
from tests.test_managed_ingest import KEY, OWNER, SECRET
from tests.test_part_ingest import Crash

FULL = backfill.BATCH
WRONG = "AAAAAAAAAAAAAAAAAAAAAAAAAAA="


def full(mapped=1):
    return backfill.Summary(mapped=mapped, handled=FULL)


def partial(mapped=1):
    return backfill.Summary(mapped=mapped, handled=FULL - 1)


class Clock:
    def __init__(self, step=0.0):
        self.now, self.step = 0.0, step

    def __call__(self):
        self.now += self.step
        return self.now


class Script:
    def __init__(self, scripts):
        self.scripts = {person: list(items) for person, items in scripts.items()}
        self.calls = []
        self.nows = []

    def __call__(self, opened, settings, photos, person, now, client=None, tools=None, limit=backfill.BATCH, notifier=None):
        self.calls.append(person.id)
        self.nows.append(now)
        step = self.scripts[person.id].pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


CANONICAL = "11111111-1111-4111-8111-111111111111"
REGISTRY = {}


def people(*ids):
    REGISTRY.clear()
    REGISTRY.update({number: SimpleNamespace(id=number, managed_backfill=backfill.ON, immich_user_id=CANONICAL) for number in ids})
    return list(REGISTRY.values())


def lookup(model, key, **kept):
    return REGISTRY.get(key)


def session():
    opened = mock.Mock()
    opened.get.side_effect = lookup
    return opened


class DrainTests(unittest.TestCase):
    def drive(self, scripts, drain=None, asked=None, **kept):
        script = Script(scripts)
        opened = session()
        left = mock.Mock(side_effect=asked) if asked is not None else mock.Mock(return_value=0)
        with mock.patch.object(backfill, "due", return_value=people(*scripts)), mock.patch.object(backfill, "run_person", script), \
                mock.patch.object(backfill.monitoring, "log"), mock.patch.object(backfill, "asked_left", left):
            total = backfill.run_all(opened, mock.Mock(), mock.Mock(), 0.0, **kept, drain=drain)
        return script.calls, total

    def drain(self, **kept):
        return backfill.Drain(**({"stop": lambda: False, "proceed": lambda: True} | kept))

    def test_the_batch_is_unchanged(self):
        self.assertEqual(backfill.BATCH, 1000)

    def test_without_a_drain_each_person_runs_one_batch(self):
        calls, _ = self.drive({1: [full()] * 5, 2: [full()] * 5})
        self.assertEqual(calls, [1, 2])

    def test_a_full_batch_is_followed_at_once_until_one_is_not_full(self):
        calls, total = self.drive({1: [full(), full(), full(), partial()]}, self.drain())
        self.assertEqual((calls, total.mapped), ([1, 1, 1, 1], 4))

    def test_the_cases_that_end_the_drain(self):
        cases = (
            ("a partial batch", {1: [partial(), full()]}, {}, [1]),
            ("no progress", {1: [full(), full(mapped=0), full()]}, {}, [1, 1]),
            ("exceptions recorded again", {1: [full(), backfill.Summary(handled=FULL, exceptions=Counter(same_shot=2, pixel_refused=1)), full()]}, {}, [1, 1]),
            ("every upload failed", {1: [full(), backfill.Summary(handled=FULL, failed=900, cleared=1), full()]}, {}, [1, 1]),
            ("items settled without Immich while others wait on it", {1: [full(), backfill.Summary(handled=FULL, cleared=1, exceptions=Counter(pending=3)), full()]}, {}, [1, 1]),
            ("only retried exceptions", {1: [full(), backfill.Summary(handled=FULL, exceptions=Counter(pending=3)), full()]}, {}, [1, 1]),
            ("the batch cap", {1: [full()] * 10}, {"batches": 4}, [1, 1, 1, 1]),
            ("the nothing-more-to-do batch", {1: [full(), backfill.Summary()]}, {}, [1, 1]),
        )
        for name, scripts, kept, expected in cases:
            with self.subTest(name):
                calls, _ = self.drive(scripts, self.drain(**kept))
                self.assertEqual(calls, expected)

    def test_a_drain_cut_short_by_its_budget_after_progress_says_it_has_more_to_do(self):
        cases = (
            ("the batch cap", {1: [full()] * 10}, {"batches": 4}, True),
            ("the seconds cap", {1: [full()] * 50}, {"seconds": 10.0, "clock": Clock(step=3.0)}, True),
            ("a partial batch", {1: [full(), partial()]}, {}, False),
            ("no progress", {1: [full(), full(mapped=0)]}, {}, False),
            ("a single item that never moves", {1: [backfill.Summary(handled=1)]}, {"batches": 1}, False),
            ("the first batch alone", {1: [full()]}, {"batches": 1}, True),
            ("a failed share check", {1: [full()] * 5}, {"proceed": lambda: False}, False),
            ("a stopping scheduler", {1: [full()] * 5}, {"stop": lambda: True}, False),
        )
        for name, scripts, kept, expected in cases:
            with self.subTest(name):
                _, total = self.drive(scripts, self.drain(**kept))
                self.assertIs(total.unfinished, expected)
        _, total = self.drive({1: [full()] * 5})
        self.assertFalse(total.unfinished)

    def test_an_item_that_left_the_waiting_set_counts_as_progress(self):
        calls, _ = self.drive({1: [backfill.Summary(handled=FULL, cleared=2), partial(mapped=0)]}, self.drain())
        self.assertEqual(calls, [1, 1])

    def test_a_mapped_item_is_progress_even_while_others_wait_on_immich(self):
        calls, _ = self.drive({1: [backfill.Summary(handled=FULL, mapped=1, exceptions=Counter(pending=3)), partial(mapped=0)]}, self.drain())
        self.assertEqual(calls, [1, 1])

    def test_a_sent_upload_counts_as_progress(self):
        calls, _ = self.drive({1: [backfill.Summary(handled=FULL, sent=2), partial(mapped=0)]}, self.drain())
        self.assertEqual(calls, [1, 1])

    def test_the_seconds_cap(self):
        calls, _ = self.drive({1: [full()] * 50}, self.drain(seconds=10.0, clock=Clock(step=3.0)))
        self.assertEqual(calls, [1, 1, 1])

    def test_a_person_whose_batch_is_postponed_is_dropped_and_the_others_go_on(self):
        for error in (immich_reconcile.NotReady("not ready"), immich.ImmichFailed("down"), OSError("disk")):
            with self.subTest(type(error).__name__):
                calls, total = self.drive({1: [full(), error], 2: [full(), full(), partial()]}, self.drain())
                self.assertEqual((calls, total.mapped), ([1, 2, 1, 2, 2], 4))

    def test_the_first_batch_of_everyone_fails_alone(self):
        calls, _ = self.drive({1: [immich.ImmichFailed("down")], 2: [partial()]}, self.drain())
        self.assertEqual(calls, [1, 2])

    def test_each_batch_takes_a_fresh_now_and_the_first_keeps_the_jobs(self):
        script = Script({1: [full()] * 4, 2: [full()] * 4})
        with mock.patch.object(backfill, "due", return_value=people(1, 2)), mock.patch.object(backfill, "run_person", script), \
                mock.patch.object(backfill.monitoring, "log"):
            backfill.run_all(session(), mock.Mock(), mock.Mock(), 100.0, drain=self.drain(batches=6, clock=Clock(step=5.0)))
        self.assertEqual(len(script.nows), 6)
        self.assertEqual(script.nows[0], 100.0)
        self.assertTrue(all(later > earlier for earlier, later in zip(script.nows, script.nows[1:], strict=False)))

    def test_a_person_switched_off_or_gone_between_batches_stops_and_the_others_go_on(self):
        cases = (
            ("switched off", lambda person: setattr(person, "managed_backfill", None)),
            ("no Immich user", lambda person: setattr(person, "immich_user_id", None)),
            ("not canonical", lambda person: setattr(person, "immich_user_id", "not-an-id")),
            ("deleted", lambda person: REGISTRY.pop(person.id)),
        )
        for name, change in cases:
            with self.subTest(name):
                script = Script({1: [full()] * 9, 2: [full()] * 9})
                first = script.__call__

                def run(opened, settings, photos, person, now, *rest, first=first, change=change, script=script):
                    found = first(opened, settings, photos, person, now, *rest)
                    if len(script.calls) == 1:
                        change(REGISTRY[1])
                    return found
                with mock.patch.object(backfill, "due", return_value=people(1, 2)), mock.patch.object(backfill, "run_person", run), \
                        mock.patch.object(backfill.monitoring, "log"):
                    backfill.run_all(session(), mock.Mock(), mock.Mock(), 0.0, drain=self.drain(batches=6))
                self.assertEqual(script.calls, [1, 2, 2, 2, 2, 2])

    def test_a_person_switched_off_and_on_again_is_drained_by_the_next_run(self):
        script = Script({1: [full(), full(), full(), full()]})
        for _ in range(2):
            people(1)
            with mock.patch.object(backfill, "due", return_value=list(REGISTRY.values())), mock.patch.object(backfill, "run_person", script), \
                    mock.patch.object(backfill.monitoring, "log"):
                backfill.run_all(session(), mock.Mock(), mock.Mock(), 0.0, drain=self.drain(batches=2))
        self.assertEqual(script.calls, [1, 1, 1, 1])

    def test_a_failed_share_check_stops_before_the_next_batch(self):
        checks = []

        def proceed():
            checks.append(1)
            return False
        calls, _ = self.drive({1: [full()] * 5, 2: [full()] * 5}, self.drain(proceed=proceed))
        self.assertEqual((calls, len(checks)), ([1, 2], 1))

    def test_a_stopping_scheduler_ends_the_drain(self):
        script = Script({1: [full()] * 9, 2: [full()] * 9})

        def stop():
            return len(script.calls) >= 3
        with mock.patch.object(backfill, "due", return_value=people(1, 2)), mock.patch.object(backfill, "run_person", script), \
                mock.patch.object(backfill.monitoring, "log"):
            backfill.run_all(session(), mock.Mock(), mock.Mock(), 0.0, drain=self.drain(stop=stop))
        self.assertEqual(script.calls, [1, 2, 1])

    def test_a_scheduler_already_stopping_runs_nothing(self):
        calls, _ = self.drive({1: [full()]}, self.drain(stop=lambda: True))
        self.assertEqual(calls, [])

    def test_people_take_turns(self):
        calls, _ = self.drive({1: [full()] * 9, 2: [full()] * 9, 3: [full()] * 9}, self.drain(batches=7))
        self.assertEqual(calls, [1, 2, 3, 1, 2, 3, 1])

    def test_a_person_who_finishes_leaves_the_turns(self):
        calls, _ = self.drive({1: [full(), full(), full(), partial()], 2: [partial()]}, self.drain())
        self.assertEqual(calls, [1, 2, 1, 1, 1])

    def test_only_the_people_a_run_was_asked_for_have_a_batch(self):
        calls, _ = self.drive({1: [full()] * 3, 2: [partial()], 3: [partial()]}, self.drain(), people={2, 3})
        self.assertEqual(calls, [2, 3])
        calls, _ = self.drive({1: [partial()], 2: [partial()]}, self.drain(), people=set())
        self.assertEqual(calls, [])

    def test_a_full_batch_is_followed_while_photos_someone_asked_to_run_now_are_left_for_a_batch_to_take(self):
        no_progress = backfill.Summary(handled=FULL, exceptions=Counter(pending=FULL))
        calls, _ = self.drive({1: [no_progress] * 5}, self.drain(), asked=[1500, 500, 0])
        self.assertEqual(calls, [1, 1, 1])
        calls, _ = self.drive({1: [backfill.Summary(handled=FULL - 1, exceptions=Counter(pending=3))] * 5}, self.drain(), asked=[1500])
        self.assertEqual(calls, [1])

    def test_the_limit_is_what_a_full_batch_means(self):
        script = Script({1: [backfill.Summary(mapped=1, handled=7), backfill.Summary(mapped=1, handled=3)]})
        with mock.patch.object(backfill, "due", return_value=people(1)), mock.patch.object(backfill, "run_person", script), mock.patch.object(backfill.monitoring, "log"):
            backfill.run_all(session(), mock.Mock(), mock.Mock(), 0.0, drain=self.drain(), limit=7)
        self.assertEqual(script.calls, [1, 1])


class JobTests(unittest.TestCase):
    def test_the_reconcile_job_drains_while_the_scheduler_runs_and_the_share_check_passes(self):
        with tempfile.TemporaryDirectory() as folder:
            engine = own_database(self)
            scheduler = jobs.build(settings_from(DARKROOM_PHOTOS_ROOT=folder, DARKROOM_DATA_DIR=folder, IMMICH_URL="http://127.0.0.1:9"), engine)
            for problem in (None, "moved"):
                with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}), \
                        mock.patch.object(scheduler.share, "problem", side_effect=[None, problem]), \
                        mock.patch.object(jobs.backfill, "run_all", return_value=backfill.Summary()) as ran:
                    scheduler.run_one("immich.reconcile", 5.0)
                    drain = ran.call_args.kwargs["drain"]
                    self.assertEqual((drain.stop(), drain.proceed()), (False, problem is None))
            scheduler.stop()
            self.assertTrue(drain.stop())


class AskedFirstTests(unittest.TestCase):
    def asked(self, world, name, at):
        item = world.google_only_item(name)
        backfill.note(world.opened, world.jo(), item.id, "pending", NOW + 50)
        row_id = world.opened.scalar(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == item.id))
        run_requests.queue(world.opened, run_requests.BACKFILL, row_id, None, at)
        world.opened.commit()
        return item.id, row_id

    def test_a_batch_tries_the_photos_someone_asked_to_run_now_before_the_others(self):
        world = BackfillWorld.seeded_world(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        _, row_id = self.asked(world, "IMG_6001.JPG", NOW + 90)
        self.assertEqual(backfill.asked_left(world.opened, jo, NOW + 100), 1)
        self.assertEqual(backfill.asked_left(world.opened, jo, NOW + 80), 0)
        report = backfill.run_person(world.opened, world.settings, world.photos, world.jo(), NOW + 100, tools=NO_PAUSE, limit=1)
        self.assertEqual(report.handled, 1)
        world.opened.expire_all()
        row = world.opened.get(ManagedBackfillItem, row_id)
        self.assertEqual((row.checked_at, row.outcome), (NOW + 100, "mapped"))
        self.assertEqual(world.count(ManagedBackfillItem), 1)
        self.assertEqual(backfill.asked_left(world.opened, world.jo(), NOW + 100), 0)

    def test_a_request_no_batch_can_reach_ends_the_follow_on_once_the_reachable_ones_are_tried(self):
        world = BackfillWorld.seeded_world(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        _, reachable = self.asked(world, "IMG_6001.JPG", NOW + 90)
        needs_you = world.google_only_item("IMG_5002.JPG")
        backfill.note(world.opened, world.jo(), needs_you.id, "missing", NOW + 50)
        stranded = world.opened.scalar(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == needs_you.id))
        run_requests.queue(world.opened, run_requests.BACKFILL, stranded, None, NOW + 90)
        world.opened.commit()
        nows = []

        def batch(opened, settings, photos, person, now, *rest):
            nows.append(now)
            if len(nows) == 1:
                opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == reachable).values(checked_at=now))
                opened.commit()
            return backfill.Summary(handled=FULL, exceptions=Counter(pending=FULL))
        with mock.patch.object(backfill, "run_person", batch), mock.patch.object(backfill.monitoring, "log"):
            backfill.run_all(world.opened, world.settings, world.photos, NOW + 100, drain=self.drain(), people={jo.id})
        self.assertEqual(len(nows), 1)
        self.assertEqual(backfill.asked_left(world.opened, world.jo(), nows[-1]), 0)

    def test_a_request_no_batch_can_reach_ends_a_real_drain_once_the_asked_photos_are_tried(self):
        world = BackfillWorld.seeded_world(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        unreadable = mock.patch.object(backfill.paths, "open_library_file", side_effect=PermissionError(13, "Permission denied"))
        with unreadable:
            backfill.run_person(world.opened, world.settings, world.photos, world.jo(), NOW + 40, tools=NO_PAUSE)
        needs_you = world.google_only_item("IMG_5002.JPG")
        backfill.note(world.opened, world.jo(), needs_you.id, "missing", NOW + 50)
        world.opened.commit()
        rows = dict(world.opened.execute(select(ManagedBackfillItem.id, ManagedBackfillItem.reason).where(ManagedBackfillItem.person_id == jo.id)).tuples().all())
        for row_id in sorted(rows):
            run_requests.queue(world.opened, run_requests.BACKFILL, row_id, None, NOW + 90)
        world.opened.commit()
        asked = sorted(row_id for row_id, reason in rows.items() if reason == "pending")
        self.assertGreaterEqual(len(asked), 2)
        self.assertEqual(rows[world.opened.scalar(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == needs_you.id))], "missing")
        with unreadable, mock.patch.object(backfill, "run_person", wraps=backfill.run_person) as batches, mock.patch.object(backfill.monitoring, "log"):
            backfill.run_all(world.opened, world.settings, world.photos, NOW + 100, tools=NO_PAUSE, drain=self.drain(), limit=1, people={jo.id})
        world.opened.expire_all()
        checked = [world.opened.get(ManagedBackfillItem, row_id) for row_id in asked]
        self.assertEqual({(row.reason, row.checked_at >= NOW + 100) for row in checked}, {("pending", True)})
        self.assertLessEqual(batches.call_count, len(asked))
        self.assertEqual(backfill.asked_left(world.opened, world.jo(), NOW + 200), 0)

    def drain(self):
        return backfill.Drain(stop=lambda: False, proceed=lambda: True, clock=Clock(step=1.0))

    def test_an_asked_photo_whose_batch_records_nothing_ends_a_real_drain_once_it_is_tried(self):
        world = BackfillWorld.seeded_world(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        item_id, row_id = self.asked(world, "IMG_5001.JPG", NOW + 90)
        real_gate, real_sent, sent = backfill.gate, backfill.Backfill.sent, []

        def removing(opened, person, number, *rest, **kept):
            return backfill.REMOVING if number == item_id else real_gate(opened, person, number, *rest, **kept)

        def sending(self, item, *rest):
            found = real_sent(self, item, *rest)
            sent.append((item.id, found))
            return found
        with mock.patch.object(backfill, "gate", removing), mock.patch.object(backfill, "run_person", wraps=backfill.run_person) as batches, \
                mock.patch.object(backfill.monitoring, "log"), mock.patch.object(backfill.Backfill, "sent", sending):
            backfill.run_all(world.opened, world.settings, world.photos, NOW + 100, tools=NO_PAUSE, drain=self.drain(), limit=1, people={jo.id})
        self.assertEqual({number for number, _ in sent}, {item_id})
        self.assertIn((item_id, (backfill.MOVED, None)), sent)
        self.assertLessEqual(batches.call_count, 2)
        self.assertLess(batches.call_count, backfill.DRAIN_BATCHES)
        world.opened.expire_all()
        row = world.opened.get(ManagedBackfillItem, row_id)
        self.assertEqual((row.outcome, row.reason, row.checked_at), ("exception", "pending", NOW + 50))

    def test_without_a_request_a_retried_photo_still_waits_behind_the_untried_ones(self):
        world = BackfillWorld.seeded_world(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        item = world.google_only_item("IMG_6001.JPG")
        backfill.note(world.opened, world.jo(), item.id, "pending", NOW + 50)
        backfill.run_person(world.opened, world.settings, world.photos, world.jo(), NOW + 100, tools=NO_PAUSE, limit=1)
        world.opened.expire_all()
        self.assertEqual(world.opened.scalar(select(ManagedBackfillItem.checked_at).where(ManagedBackfillItem.item_id == item.id)), NOW + 50)


def three_photos(builder):
    builder.photo("IMG_5001.JPG", gps=(45.4, 12.3), description="A made-up quay", part=0)
    builder.photo("IMG_5002.JPG", gps=(46.1, 11.2), part=0)
    builder.photo("IMG_5003.JPG", gps=(44.2, 10.1), part=0)


class Pauses:
    def __init__(self, world=None, after=None):
        self.seconds, self.world, self.after = [], world, after

    def __call__(self, seconds):
        self.seconds.append(seconds)
        if self.after is not None and len(self.seconds) == self.after:
            self.world.fake.state.omit_size = False

    def tools(self):
        return backfill.Tools(pause=self)


class VerificationTests(unittest.TestCase):
    def world(self):
        return BackfillWorld.ran(self, three_photos, 1)[0]

    def states(self, world):
        world.opened.expire_all()
        return Counter(world.opened.execute(select(ManagedImportReceipt.state)).scalars().all())

    def mapped(self, world):
        world.opened.expire_all()
        return world.opened.execute(select(ManagedBackfillItem.outcome)).scalars().all().count("mapped")

    def test_a_size_not_yet_reported_leaves_the_receipts_returned_and_pauses_only_between_rounds(self):
        world = self.world()
        world.fake.state.omit_size = True
        pauses = Pauses()
        with no_leaks(self, KEY, SECRET, world.fake.url):
            summary = world.backfill(tools=pauses.tools())
        self.assertEqual(pauses.seconds, [backfill.ROUND_SECONDS] * (backfill.VERIFY_ROUNDS - 1))
        self.assertEqual((self.states(world), self.mapped(world), summary.unverified, summary.sent), (Counter(returned=3), 0, 3, 3))
        world.opened.expire_all()
        self.assertEqual(world.opened.execute(select(ManagedAssetVersion.id)).all(), [])
        self.assertEqual(world.report(), {"pending": ["IMG_5001.JPG", "IMG_5002.JPG", "IMG_5003.JPG"]})

    def test_the_batch_pass_verifies_what_a_later_round_can_confirm(self):
        for after in (1, 2):
            with self.subTest(after=after):
                world = BackfillWorld.ran(self, three_photos, 1)[0]
                world.fake.state.omit_size = True
                pauses = Pauses(world, after)
                summary = world.backfill(tools=pauses.tools())
                self.assertEqual((self.states(world), self.mapped(world), summary.unverified, len(pauses.seconds)), (Counter(committed=3), 3, 0, after))
                self.assertEqual(len(world.uploads()), 3)

    def test_what_stays_unverified_is_resumed_by_the_next_run_without_a_second_upload(self):
        world = self.world()
        world.fake.state.omit_size = True
        world.backfill(tools=Pauses().tools())
        world.fake.state.omit_size = False
        pauses = Pauses()
        world.backfill(at=backfill.time.time() + 1, tools=pauses.tools())
        self.assertEqual((self.states(world), self.mapped(world), len(world.uploads()), pauses.seconds), (Counter(committed=3), 3, 3, []))

    def test_an_upload_is_sent_and_read_once_with_no_pause_when_the_size_is_known(self):
        world = self.world()
        pauses = Pauses()
        summary = world.backfill(tools=pauses.tools())
        self.assertEqual((self.states(world), pauses.seconds, summary.unverified, summary.mapped), (Counter(committed=3), [], 0, 3))

    def test_a_wrong_checksum_or_size_is_never_verified_or_released(self):
        cases = (
            ("checksum", {"checksum": WRONG}, "unusable"),
            ("size", {"reported_size": 1}, None),
        )
        for name, changes, hold in cases:
            with self.subTest(name):
                world = BackfillWorld.ran(self, three_photos, 1)[0]
                world.fake.state.omit_size = True
                world.backfill(tools=Pauses().tools())
                world.fake.state.omit_size = False
                for asset in world.fake.state.assets:
                    for field, value in changes.items():
                        setattr(asset, field, value)
                world.backfill(at=backfill.time.time() + 1, tools=Pauses().tools())
                world.opened.expire_all()
                rows = world.opened.execute(select(ManagedImportReceipt)).scalars().all()
                self.assertEqual(({row.state for row in rows}, {row.metadata_hold for row in rows}, self.mapped(world)), ({"returned"}, {hold}, 0))
                self.assertEqual(world.opened.execute(select(ManagedAssetVersion.id)).all(), [])

    def test_a_crash_at_each_step_resumes_from_the_receipt(self):
        steps = (
            (managed_upload, "read_back", "returned"),
            (managed_metadata, "verify_metadata", "bytes_verified"),
            (managed_metadata, "commit_compound", None),
        )
        for module, name, left in steps:
            with self.subTest(name):
                world = self.world()
                real = getattr(module, name)

                def crash(*args, **kwargs):
                    raise Crash()
                with mock.patch.object(module, name, crash), self.assertRaises(Crash):
                    world.backfill(tools=Pauses().tools())
                world.opened.rollback()
                if left is not None:
                    self.assertIn(left, self.states(world))
                self.assertEqual(self.mapped(world), 0)
                with mock.patch.object(module, name, real):
                    world.backfill(at=backfill.time.time() + 1, tools=Pauses().tools())
                self.assertEqual((self.states(world), self.mapped(world), len(world.uploads())), (Counter(committed=3), 3, 3))

    def test_a_crash_in_the_batch_pass_resumes_after_a_size_that_arrives_late(self):
        world = self.world()
        world.fake.state.omit_size = True
        pauses = Pauses(world, 1)

        def crash(*args, **kwargs):
            raise Crash()
        with mock.patch.object(managed_metadata, "verify_metadata", crash), self.assertRaises(Crash):
            world.backfill(tools=pauses.tools())
        world.opened.rollback()
        self.assertEqual((self.states(world).get("committed", 0), self.mapped(world)), (0, 0))
        world.backfill(at=backfill.time.time() + 1, tools=Pauses().tools())
        self.assertEqual((self.states(world), self.mapped(world), len(world.uploads())), (Counter(committed=3), 3, 3))

    def test_one_log_line_per_batch_with_counts_only(self):
        world = self.world()
        world.fake.state.omit_size = True
        with mock.patch.object(backfill.monitoring, "log") as logged:
            world.backfill(tools=Pauses().tools())
        lines = [call for call in logged.call_args_list if call.args == ("backfill batch",)]
        self.assertEqual(len(lines), 1)
        fields = lines[0].kwargs
        self.assertEqual(sorted(fields), ["declined", "failed", "items", "left_after", "left_before", "mapped", "person", "seconds", "sent", "unverified"])
        self.assertEqual((fields["items"], fields["mapped"], fields["sent"], fields["unverified"]), (3, 0, 3, 3))
        self.assertTrue(all(isinstance(value, int) for value in fields.values()))

    def late(self, world, seen):
        real = immich.ManagedReader.extracted

        def extracted(reader, asset_id):
            asset, found = real(reader, asset_id)
            return asset, seen(found)
        return mock.patch.object(immich.ManagedReader, "extracted", extracted)

    def holds(self):
        written = []
        real = managed_upload.move

        def move(opened, row, before, now, *checks, **values):
            if "metadata_hold" in values:
                written.append(values["metadata_hold"])
            return real(opened, row, before, now, *checks, **values)
        return written, mock.patch.object(managed_upload, "move", move)

    def test_metadata_that_appears_late_never_writes_a_mismatch_hold(self):
        world = self.world()
        flip = {"ready": False}

        def seen(found):
            return found if flip["ready"] else immich.Extracted(None, None, None, None, None)

        class Late(Pauses):
            def __call__(self, seconds):
                super().__call__(seconds)
                flip["ready"] = True
        pauses = Late()
        written, patched = self.holds()
        with self.late(world, seen), patched:
            summary = world.backfill(tools=pauses.tools())
        self.assertNotIn("mismatch", written)
        self.assertEqual((self.states(world), self.mapped(world), summary.exceptions, len(pauses.seconds)), (Counter(committed=3), 3, Counter(), 1))

    def test_metadata_that_truly_differs_is_held_only_after_the_last_round(self):
        world = self.world()
        pauses, marks = Pauses(), []

        def seen(found):
            return immich.Extracted(found.taken, found.zone, found.latitude, found.longitude, "another description")
        real = managed_upload.move

        def move(opened, row, before, now, *checks, **values):
            if values.get("metadata_hold") == "mismatch":
                marks.append(len(pauses.seconds))
            return real(opened, row, before, now, *checks, **values)
        with self.late(world, seen), mock.patch.object(managed_upload, "move", move):
            summary = world.backfill(tools=pauses.tools())
        self.assertEqual(marks, [backfill.VERIFY_ROUNDS - 1] * 3)
        self.assertEqual((self.states(world), self.mapped(world), summary.exceptions), (Counter(bytes_verified=3), 0, Counter(mismatch=3)))

    def test_switching_the_backfill_off_after_a_batch_uploads_nothing_more(self):
        world = BackfillWorld.ran(self, three_photos, 1)[0]
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        real = backfill.run_person
        calls = []

        def run(opened, settings, photos, person, now, client=None, tools=None, limit=backfill.BATCH, notifier=None):
            calls.append(now)
            report = real(opened, settings, photos, person, now, client, tools, limit, notifier)
            person.managed_backfill = None
            opened.commit()
            return report
        drain = backfill.Drain(stop=lambda: False, proceed=lambda: True)
        with mock.patch.object(backfill, "run_person", run):
            backfill.run_all(world.opened, world.settings, world.photos, NOW + 100, tools=Pauses().tools(), drain=drain, limit=1)
        self.assertEqual((len(calls), len(world.uploads())), (1, 1))
        world.jo().managed_backfill = backfill.ON
        world.opened.commit()
        backfill.run_all(world.opened, world.settings, world.photos, NOW + 200, tools=Pauses().tools(), drain=drain, limit=1)
        self.assertEqual((self.states(world), len(world.uploads())), (Counter(committed=3), 3))

    def drained(self, world, limit):
        calls = []
        real = backfill.run_person

        def run(*args, **kwargs):
            report = real(*args, **kwargs)
            calls.append(report)
            return report
        with mock.patch.object(backfill, "run_person", run):
            backfill.run_all(world.opened, world.settings, world.photos, NOW + 100, tools=Pauses().tools(), limit=limit,
                             drain=backfill.Drain(stop=lambda: False, proceed=lambda: True))
        return calls

    def test_refused_or_failed_uploads_are_not_sent_and_stop_the_drain(self):
        for status in (413, 500):
            with self.subTest(status=status):
                world = self.world()
                jo = world.jo()
                jo.managed_backfill = backfill.ON
                world.opened.commit()
                world.fake.state.intercept = lambda method, path, slug, status=status: status if (method, path) == ("POST", "/api/assets") else None
                calls = self.drained(world, 1)
                self.assertEqual(len(calls), 1)
                self.assertEqual((calls[0].sent, calls[0].failed > 0, calls[0].mapped), (0, True, 0))
                world.opened.expire_all()
                rows = world.opened.execute(select(ManagedImportReceipt)).scalars().all()
                self.assertEqual({row.asset_id for row in rows}, {None})
                self.assertEqual(len(world.fake.state.assets), 0)

    def causes_logged(self, world, tools=None):
        with mock.patch.object(backfill.monitoring, "log", wraps=backfill.monitoring.log) as logged:
            summary = world.backfill(tools=tools or Pauses().tools())
        lines = [call.kwargs for call in logged.call_args_list if call.args == ("backfill pending causes",)]
        return summary, lines

    def test_each_batch_logs_why_its_photos_stayed_pending_by_cause(self):
        cases = ((413, Counter(refused_http_413=3)), (403, Counter(refused_http_403=3)), (500, Counter(uncertain_http_500=3)))
        for status, causes in cases:
            with self.subTest(status=status):
                world = self.world()
                world.fake.state.intercept = lambda method, path, slug, status=status: status if (method, path) == ("POST", "/api/assets") else None
                with no_leaks(self, KEY, SECRET, world.fake.url):
                    summary, lines = self.causes_logged(world)
                self.assertEqual((summary.sent, summary.failed, summary.causes), (0, 3, causes))
                self.assertEqual(len(lines), 1)
                self.assertEqual({name: value for name, value in lines[0].items() if name != "person"}, dict(causes))
                self.assertTrue(all(isinstance(value, int) for value in lines[0].values()))

    def test_a_refused_400_names_immichs_reason_from_a_fixed_set(self):
        world = self.world()
        world.fake.state.quotas[OWNER] = 1
        with no_leaks(self, KEY, SECRET, world.fake.url, "IMG_5001", "Quota has been"):
            summary, lines = self.causes_logged(world)
        self.assertEqual((summary.sent, summary.failed, summary.causes), (0, 3, Counter(refused_http_400_quota=3)))
        self.assertEqual([{name: value for name, value in line.items() if name != "person"} for line in lines], [{"refused_http_400_quota": 3}])
        world.fake.state.quotas.clear()
        summary, lines = self.causes_logged(world)
        self.assertEqual((summary.sent, summary.causes, lines), (3, Counter(), []))

    def diagnostics_logged(self, world):
        with mock.patch.object(backfill.monitoring, "log", wraps=backfill.monitoring.log) as logged:
            summary = world.backfill(tools=Pauses().tools())
        return summary, {call.args[0]: {name: value for name, value in call.kwargs.items() if name != "person"}
                         for call in logged.call_args_list if (call.args and call.args[0].startswith("backfill pending ")) or call.args == ("backfill immich account",)}

    def test_a_refused_batch_logs_its_photos_by_kind_size_bytes_and_the_persons_quota(self):
        world = self.world()
        world.fake.state.quotas[OWNER] = 1
        with no_leaks(self, KEY, SECRET, world.fake.url, "IMG_5001", "Quota has been"):
            summary, lines = self.diagnostics_logged(world)
        stalled = list(summary.stalled.values())
        cause = "refused_http_400_quota"
        self.assertEqual({one.cause for one in stalled}, {cause})
        self.assertEqual(lines["backfill pending by kind"], {f"{cause}__photo_jpeg": 3})
        self.assertEqual(sum(lines["backfill pending by size"].values()), 3)
        self.assertTrue(all(name.startswith(f"{cause}__under_") for name in lines["backfill pending by size"]))
        self.assertEqual(lines["backfill pending bytes"], {cause: sum(one.bytes for one in stalled)})
        self.assertEqual(lines["backfill immich account"], {"read": "ok", "version": world.fake.state.version, "pending_bytes": sum(one.bytes for one in stalled),
                                                           "used_bytes": 0, "quota": "limited", "quota_bytes": 1, "free_bytes": 1, "over_quota": False})
        self.assertEqual(lines["backfill pending age"]["items"], 3)
        for line in lines.values():
            self.assertTrue(all(isinstance(value, int | str | bool) for value in line.values()))

    def test_the_quota_read_failing_is_logged_as_a_fixed_class_and_changes_nothing(self):
        world = self.world()
        sent = []

        def intercept(method, path, slug):
            if (method, path) == ("POST", "/api/assets"):
                sent.append(path)
                return 400
            return 503 if sent and (method, path) == ("GET", "/api/users/me") else None
        world.fake.state.intercept = intercept
        summary, lines = self.diagnostics_logged(world)
        self.assertEqual((summary.sent, len(summary.stalled)), (0, 3))
        self.assertEqual(lines["backfill immich account"], {"read": "failed_http_503"})
        world.opened.expire_all()
        self.assertEqual({row.reason for row in world.opened.execute(select(ManagedBackfillItem)).scalars()}, {"pending"})

    def test_the_pending_age_counts_how_long_photos_have_stayed_pending_and_how_many_were_tried_again(self):
        world = self.world()
        world.fake.state.intercept = lambda method, path, slug: 400 if (method, path) == ("POST", "/api/assets") else None
        self.diagnostics_logged(world)
        rows = world.opened.execute(select(ManagedBackfillItem).order_by(ManagedBackfillItem.id)).scalars().all()
        at = NOW + 100
        for row, (age, checked) in zip(rows, ((10 * 86400.0, 3600.0), (2 * 3600.0, 0.0), (30.0, 0.0)), strict=True):
            row.since, row.checked_at = at - age, at - age + checked
        world.opened.commit()
        found = backfill.backfill_diagnostics.pending_ages(world.opened, world.jo().id, at)
        self.assertEqual(found, {"items": 3, "checked_again": 1, "oldest_hours": 240, "7d_or_more": 1, "under_6h": 1, "under_1h": 1})
        self.assertEqual(backfill.backfill_diagnostics.pending_ages(world.opened, world.jo().id + 99, at), {})
        _summary, lines = self.diagnostics_logged(world)
        self.assertEqual(lines["backfill pending age"]["7d_or_more"], 1)

    def test_photos_darkroom_says_it_is_on_that_the_batch_no_longer_selects_are_counted_by_why(self):
        world = self.world()
        world.fake.state.intercept = lambda method, path, slug: 400 if (method, path) == ("POST", "/api/assets") else None
        _summary, lines = self.diagnostics_logged(world)
        self.assertNotIn("backfill pending outside the batch", lines)
        rows = world.opened.execute(select(ManagedBackfillItem).order_by(ManagedBackfillItem.id)).scalars().all()
        unknown, moved, waiting = (world.opened.get(MediaItem, row.item_id) for row in rows)
        unknown.sha1 = backfill.UNKNOWN_SHA1
        moved.path = moved.path.replace("/google-only/", "/elsewhere/")
        world.opened.get(Export, waiting.export_id).status = "importing"
        world.opened.commit()
        checked = {row.id: row.checked_at for row in rows}
        with no_leaks(self, "IMG_5001", "IMG_5002", "IMG_5003", "elsewhere"):
            summary, lines = self.diagnostics_logged(world)
        self.assertEqual(lines["backfill pending outside the batch"],
                         {"items": 3, "pending__export_importing": 1, "pending__outside_folders": 1, "pending__unknown_contents": 1})
        self.assertEqual((summary.handled, summary.left_after), (0, 0))
        world.opened.expire_all()
        self.assertEqual({row.id: row.checked_at for row in world.opened.execute(select(ManagedBackfillItem)).scalars()}, checked)

    def test_the_outside_causes_name_another_person_and_a_photo_moved_to_another_person(self):
        world = self.world()
        jo = world.jo()
        item = SimpleNamespace(id=0, person_id=jo.id, sha1="1" * 40, source="takeout", path=f"{jo.slug}/google-only/x.jpg")
        self.assertEqual(backfill.outside_cause(world.opened, jo, SimpleNamespace(**{**vars(item), "person_id": jo.id + 99}), None), "other_person")
        self.assertEqual(backfill.outside_cause(world.opened, jo, item, "failed"), "other")
        with mock.patch.object(backfill.transfer_ledger, "transferred", return_value=True):
            self.assertEqual(backfill.outside_cause(world.opened, jo, item, "imported"), "transferred")

    def test_a_batch_with_nothing_pending_reads_no_quota(self):
        world = self.world()
        summary, lines = self.diagnostics_logged(world)
        self.assertEqual((summary.sent, lines), (3, {}))
        self.assertNotIn(("GET", "/api/server/about"), world.fake.requests())

    def test_a_retry_that_still_fails_names_the_cause_where_it_used_to_say_only_failed(self):
        world = self.world()
        world.fake.state.intercept = lambda method, path, slug: 403 if (method, path) == ("POST", "/api/assets") else None
        self.causes_logged(world)
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets") else None
        summary, lines = self.causes_logged(world)
        self.assertEqual((summary.sent, summary.failed, summary.causes), (0, 3, Counter(uncertain_http_503=3)))
        self.assertEqual(len(lines), 1)

    def test_a_checksum_recheck_that_fails_is_its_own_cause(self):
        world = self.world()
        world.fake.state.intercept = lambda method, path, slug: 403 if (method, path) == ("POST", "/api/assets") else None
        self.causes_logged(world)
        world.fake.state.intercept = lambda method, path, slug: 502 if (method, path) == ("POST", "/api/assets/bulk-upload-check") else None
        summary, _lines = self.causes_logged(world)
        self.assertEqual((summary.sent, summary.causes), (0, Counter(recheck_failed_http_502=3)))

    def test_a_batch_that_sends_everything_logs_no_causes(self):
        world = self.world()
        summary, lines = self.causes_logged(world)
        self.assertEqual((summary.sent, summary.causes, lines), (3, Counter(), []))

    def test_revisited_items_alone_make_the_drain_stop_after_one_batch(self):
        world = BackfillWorld(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        rows = [MediaItem(person_id=jo.id, source="takeout", path=f"jo/google-only/2030/01/IMG_{number:04d}.JPG", sha1=f"{number:040x}", bytes=1,
                          sidecar_from_still=False, indexed_at=NOW) for number in range(1, 9)]
        world.opened.add_all(rows)
        world.opened.flush()
        world.opened.add_all(ManagedBackfillItem(person_id=jo.id, item_id=row.id, outcome="exception", reason="pending", checked_at=NOW, since=NOW) for row in rows)
        world.opened.commit()
        calls = self.drained(world, 2)
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0].handled, calls[0].sent, calls[0].cleared), (2, 0, 0))

    def test_a_mismatch_hold_has_its_facts_refreshed_when_the_difference_changes(self):
        world = self.world()

        def one(found):
            return immich.Extracted(found.taken, found.zone, found.latitude, found.longitude, "another description")

        def two(found):
            return immich.Extracted(found.taken, found.zone, 0.5, 0.5, "another description")
        facts = []
        for seen, at in ((one, NOW + 100), (two, NOW + 200)):
            with self.late(world, seen):
                world.backfill(at=at, tools=Pauses().tools())
            world.opened.expire_all()
            facts.append(sorted(row.hold_facts for row in world.opened.execute(select(ManagedImportReceipt)).scalars()))
        self.assertTrue(all(value is not None for value in facts[0] + facts[1]))
        self.assertNotEqual(facts[0], facts[1])

    def test_the_pending_count_is_taken_after_the_batch_pass(self):
        world = self.world()
        world.fake.state.omit_size = True
        pauses = Pauses(world, 1)
        summary = world.backfill(tools=pauses.tools())
        self.assertEqual((summary.mapped, summary.exceptions), (3, Counter()))
        again = self.world()
        again.fake.state.omit_size = True
        self.assertEqual(again.backfill(tools=Pauses().tools()).exceptions, Counter(pending=3))

    def test_the_batch_pass_takes_a_fresh_now_each_round(self):
        world = self.world()
        world.fake.state.omit_size = True
        pauses = Pauses(world, 2)
        tools = backfill.Tools(pause=pauses, clock=Clock(step=7.0))
        world.backfill(at=NOW + 100, tools=tools)
        world.opened.expire_all()
        stamps = world.opened.execute(select(ManagedImportReceipt.bytes_verified_at)).scalars().all()
        self.assertEqual(len(stamps), 3)
        self.assertTrue(all(stamp is not None and stamp > NOW + 100 for stamp in stamps))

    def test_the_import_path_keeps_its_polls(self):
        self.assertEqual((managed_upload.POLLS, managed_upload.POLL_SECONDS), (5, 2.0))
        for function in (managed_upload.read_back, managed_upload.returned, managed_upload.send, managed_upload.upload_receipt, managed_metadata.complete_receipt,
                         managed_metadata.verify_metadata):
            with self.subTest(function.__name__):
                self.assertEqual(inspect.signature(function).parameters["polls"].default, managed_upload.POLLS)


if __name__ == "__main__":
    unittest.main()
