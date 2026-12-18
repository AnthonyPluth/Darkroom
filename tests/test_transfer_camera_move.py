import unittest
import uuid
from unittest import mock

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from darkroom.dates import utc_now
from darkroom.server import handler, jobs
from darkroom.domain import transfer_camera_move, transfer_cameras, transfer_engine, transfer_library, transfer_view
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Transfer, TransferCameraMove, TransferHiddenCamera, TransferItem
from tests import test_transfer_cameras as cameras
from tests.test_transfer_start import NO_PAUSE, NOW, UNHURRIED, StartCase, Statements

SMALL = 2
READ_SECONDS = 0.04
CHUNK = transfer_camera_move.CHUNK
PAGE = transfer_cameras.CAMERA_PAGE
SCALED_CHUNK = 2
SCALED_PAGE = 40
SCALED_READ_SECONDS = READ_SECONDS * CHUNK / SCALED_CHUNK


def scaled(photos):
    return photos * SCALED_PAGE // PAGE


class Crash(BaseException):
    pass


class MoveCase(StartCase):
    def setUp(self):
        super().setUp()
        transfer_library.invalidate_library()

    def camera(self, label="Example DemoPhone 1"):
        return next(found["id"] for found in self.cameras()[1]["cameras"] if found["label"] == label)

    def begin(self, camera, since="", until="", recipient=None):
        wanted = self.sam["id"] if recipient is None else recipient
        return self.call("POST", f"/api/transfer/cameras/{camera}/move", {"recipient": wanted, "since": since, "until": until})

    def job(self, times=1, budget=0.0, clock=None):
        for step in range(times):
            with db.session(self.engine) as opened:
                transfer_camera_move.run_all(opened, self.settings, utc_now().timestamp() + step, immich.Client.at(self.settings), budget, *([clock] if clock else []))

    def move(self, move_id):
        return self.call("GET", f"/api/transfer/moves/{move_id}")

    def small_pages(self):
        for name in ("CAMERA_PAGE", "PAGE"):
            patch = mock.patch.object(transfer_cameras, name, SMALL)
            patch.start()
            self.addCleanup(patch.stop)

    def states(self):
        with db.session(self.engine) as opened:
            return [row.state for row in opened.execute(select(TransferItem).order_by(TransferItem.id)).scalars()]


class WholeCameraTests(MoveCase):
    def test_every_photo_of_the_camera_is_planned_in_one_transfer_without_any_ids_from_the_page(self):
        self.small_pages()
        for number in range(1, 6):
            self.add(number)
        self.add(6, model="Compact C3")
        camera = self.camera()
        status, started = self.begin(camera)
        self.assertEqual((status, started["state"], started["found"], started["transfer"]), (201, "resolving", 0, None))
        self.job()
        self.assertEqual((self.move(started["id"])[1]["found"], len(self.states())), (2, 2))
        self.job(times=8)
        done = self.move(started["id"])[1]
        self.assertEqual((done["state"], done["found"], done["transfer"]["counts"]["total"]), ("done", 5, 5))
        with db.session(self.engine) as opened:
            self.assertEqual(opened.execute(select(func.count()).select_from(Transfer)).scalar_one(), 1)
            planned = {row.source_asset_id for row in opened.execute(select(TransferItem)).scalars()}
        self.assertEqual(planned, {cameras.asset_id(number) for number in range(1, 6)})
        self.assertEqual(self.deletes(), [])

    def test_the_one_thousand_photo_cap_does_not_apply_to_a_whole_camera(self):
        self.fake.state.page_size = 1000
        for number in range(1, 1202):
            self.add(number)
        status, started = self.begin(self.camera())
        self.assertEqual(status, 201)
        self.job(times=3, budget=600.0)
        done = self.move(started["id"])[1]
        self.assertEqual((done["state"], done["found"], done["transfer"]["counts"]["total"]), ("done", 1201, 1201))
        self.assertGreater(done["found"], transfer_view.MOST_PER_START)

    def test_the_date_range_limits_the_photos_by_utc_day_and_a_blank_range_takes_all(self):
        self.add(1, taken="2016-03-05")
        self.add(2, taken="2016-04-05")
        self.add(3, taken="2016-05-05")
        status, started = self.begin(self.camera(), since="2016-04-01", until="2016-04-30")
        self.assertEqual(status, 201)
        self.job()
        self.assertEqual(self.move(started["id"])[1]["transfer"]["counts"]["total"], 1)
        with db.session(self.engine) as opened:
            self.assertEqual([row.source_asset_id for row in opened.execute(select(TransferItem)).scalars()], [cameras.asset_id(2)])

    def test_nothing_is_copied_or_trashed_while_the_camera_is_still_being_listed(self):
        self.small_pages()
        for number in range(1, 6):
            self.add(number)
        self.begin(self.camera())
        self.job()
        with db.session(self.engine) as opened:
            transfer_engine.run_all(opened, self.settings, NOW, immich.Client.at(self.settings), NO_PAUSE, budget=UNHURRIED)
        self.assertEqual(set(self.states()), {"planned"})
        self.assertEqual(self.deletes(), [])
        self.job(times=8)
        self.tick(times=12)
        self.assertNotEqual(set(self.states()), {"planned"})

    def test_a_slice_that_cannot_reach_immich_is_tried_again_and_nothing_is_lost_or_doubled(self):
        self.small_pages()
        for number in range(1, 6):
            self.add(number)
        _status, started = self.begin(self.camera())
        self.job()
        with mock.patch.object(transfer_view, "start", side_effect=immich.Unavailable("down")):
            self.job()
        again = self.move(started["id"])[1]
        self.assertEqual((again["state"], again["found"]), ("resolving", 2))
        self.job(times=10)
        done = self.move(started["id"])[1]
        self.assertEqual((done["state"], done["found"], len(self.states())), ("done", 5, 5))

    def test_a_slice_whose_progress_was_lost_is_planned_again_without_duplicates(self):
        self.small_pages()
        for number in range(1, 5):
            self.add(number)
        _status, started = self.begin(self.camera())
        self.job()
        with db.session(self.engine, writing=True) as opened:
            row = opened.get(TransferCameraMove, started["id"])
            row.cursor, row.found = None, 0
        self.job(times=10)
        self.assertEqual((len(self.states()), self.move(started["id"])[1]["state"]), (4, "done"))

    def test_a_key_that_is_not_an_administrators_fails_the_move_with_the_known_message(self):
        self.fake.state.admins = ()
        self.add(1)
        _status, started = self.begin(self.camera())
        self.job()
        failed = self.move(started["id"])[1]
        self.assertEqual((failed["state"], failed["code"], failed["reason"]), ("failed", "not_admin", transfer_engine.NOT_ADMIN))
        self.assertEqual(self.states(), [])
        self.assertEqual(self.job_count(), 0)

    def job_count(self):
        with db.session(self.engine) as opened:
            return transfer_camera_move.run_all(opened, self.settings, NOW, immich.Client.at(self.settings))

    def test_the_pages_are_read_from_the_variants_kept_on_the_move_not_from_a_new_survey_each_time(self):
        self.small_pages()
        for number in range(1, 6):
            self.add(number)
        _status, started = self.begin(self.camera())
        with mock.patch.object(transfer_cameras, "survey", side_effect=AssertionError("surveyed")):
            self.job(times=10)
        self.assertEqual((self.move(started["id"])[1]["state"], len(self.states())), ("done", 5))

    def test_a_range_is_the_local_days_the_person_picked(self):
        taken = (("2016-03-06T07:30:00.000Z", "UTC-8"), ("2016-03-05T23:30:00.000Z", "UTC+9"), ("2016-03-05T12:00:00.000Z", "UTC"), ("2016-03-04T20:00:00.000Z", "UTC-8"))
        for number, (when, zone) in enumerate(taken, 1):
            self.fake.add_asset(cameras.FakeAsset(cameras.asset_id(number), cameras.OWNER, cameras.jpeg(), f"IMG_{number}.JPG",
                                                  exif={**cameras.exif("Example", "DemoPhone 1", "2016-03-05"), "dateTimeOriginal": when, "timeZone": zone}))
        _status, started = self.begin(self.camera(), since="2016-03-05", until="2016-03-05")
        self.job(times=6)
        with db.session(self.engine) as opened:
            planned = sorted(row.source_asset_id for row in opened.execute(select(TransferItem)).scalars())
        self.assertEqual(planned, [cameras.asset_id(1), cameras.asset_id(3)])
        self.assertEqual(self.move(started["id"])[1]["state"], "done")

    def test_a_move_never_plans_another_persons_photo_even_when_the_search_returns_it(self):
        self.add(1)
        self.add(2)
        self.add(3, owner=cameras.OTHER)
        self.fake.state.shared.add(cameras.asset_id(3))
        self.fake.state.search_shared = True
        _status, started = self.begin(self.camera())
        self.job()
        with db.session(self.engine) as opened:
            planned = sorted(row.source_asset_id for row in opened.execute(select(TransferItem)).scalars())
        self.assertEqual(planned, [cameras.asset_id(1), cameras.asset_id(2)])
        self.assertEqual(self.move(started["id"])[1]["found"], 2)

    def test_the_engine_waits_for_every_transfer_of_a_person_while_any_of_their_camera_moves_is_still_listing(self):
        self.small_pages()
        for number in range(1, 4):
            self.add(number)
        self.add(10, model="Compact C3")
        self.add(11, model="Compact C3")
        self.add(12, model="Compact C3")
        first = self.begin(self.camera("Example DemoPhone 1"))[1]
        self.job(times=10)
        self.assertEqual(self.move(first["id"])[1]["state"], "done")
        second = self.begin(self.camera("Example Compact C3"))[1]
        self.job()
        self.assertEqual(self.move(second["id"])[1]["state"], "resolving")
        with db.session(self.engine) as opened:
            transfer_engine.run_all(opened, self.settings, NOW, immich.Client.at(self.settings), NO_PAUSE, budget=UNHURRIED)
        self.assertEqual(set(self.states()), {"planned"})
        self.job(times=10)
        self.tick(times=3)
        self.assertNotEqual(set(self.states()), {"planned"})

    def test_a_new_move_of_the_same_camera_plans_into_a_new_transfer_and_never_reopens_a_finished_one(self):
        for number in range(1, 4):
            self.add(number)
        first = self.begin(self.camera())[1]
        self.job(times=4)
        self.tick(times=6)
        with db.session(self.engine) as opened:
            earlier = opened.get(TransferCameraMove, first["id"]).transfer_id
            self.assertEqual(opened.get(Transfer, earlier).state, "finished")
        self.add(4)
        self.add(5)
        second = self.begin(self.camera())[1]
        self.job(times=4)
        self.assertEqual(self.move(second["id"])[1]["state"], "done")
        with db.session(self.engine) as opened:
            later = opened.get(TransferCameraMove, second["id"]).transfer_id
            self.assertNotEqual(later, earlier)
            self.assertEqual(opened.get(Transfer, earlier).state, "finished")
            left = opened.execute(select(TransferItem.id).where(TransferItem.transfer_id == earlier, TransferItem.state.not_in(transfer_engine.TERMINAL))).all()
            fresh = {row.source_asset_id for row in opened.execute(select(TransferItem).where(TransferItem.transfer_id == later, TransferItem.state == "planned")).scalars()}
        self.assertEqual(left, [])
        self.assertLessEqual({cameras.asset_id(4), cameras.asset_id(5)}, fresh)

    def test_the_route_refuses_what_it_should(self):
        self.add(1)
        camera = self.camera()
        self.assertEqual(self.begin(camera, recipient=999)[0], 409)
        self.assertEqual(self.begin(camera, since="yesterday")[0], 400)
        self.assertEqual(self.begin("nope")[0], 404)
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{camera}/move", {"recipient": "x", "since": "", "until": ""})[0], 400)
        first = self.begin(camera)
        self.assertEqual(first[0], 201)
        status, body = self.begin(camera)
        self.assertEqual((status, body["error"]), (409, transfer_camera_move.ALREADY))
        self.assertEqual(self.move(first[1]["id"])[0], 200)
        self.assertEqual(self.move(9999)[0], 404)
        self.assertEqual(self.move("abc")[0], 404)

    def test_another_person_cannot_read_a_move(self):
        self.add(1)
        started = self.begin(self.camera())[1]
        with db.session(self.engine) as opened:
            sam = opened.get(transfer_camera_move.Person, self.sam["id"])
            opened.expunge(sam)
            with self.assertRaises(LookupError):
                transfer_camera_move.view_of(opened, sam, started["id"])


class LinkIsAtomicTests(MoveCase):
    def test_a_crash_right_after_a_page_is_planned_leaves_the_transfer_linked_with_its_progress(self):
        self.small_pages()
        for number in range(1, 6):
            self.add(number)
        started = self.begin(self.camera())[1]
        real = Session.commit
        calls = []

        def crashing(opened):
            calls.append(1)
            real(opened)
            if len(calls) == 1:
                raise Crash()

        with mock.patch.object(Session, "commit", crashing), self.assertRaises(Crash):
            self.job()
        with db.session(self.engine) as opened:
            row = opened.get(TransferCameraMove, started["id"])
            self.assertEqual((row.transfer_id is not None, row.found, row.cursor is not None, row.state), (True, 2, True, "resolving"))
            self.assertEqual(len(self.states()), 2)
        with db.session(self.engine) as opened:
            transfer_engine.run_all(opened, self.settings, NOW, immich.Client.at(self.settings), NO_PAUSE, budget=UNHURRIED)
        self.assertEqual(set(self.states()), {"planned"})
        self.job(times=10)
        self.assertEqual((len(self.states()), self.move(started["id"])[1]["state"]), (5, "done"))


class TickBudgetTests(MoveCase):
    def clocked(self, per_start=1.0):
        now = [0.0]
        real = transfer_view.start

        def costly(*args, **kwargs):
            now[0] += per_start
            return real(*args, **kwargs)

        patch = mock.patch.object(transfer_view, "start", costly)
        patch.start()
        self.addCleanup(patch.stop)
        return lambda: now[0]

    def planned(self):
        with db.session(self.engine) as opened:
            return sorted(row.source_asset_id for row in opened.execute(select(TransferItem)).scalars())

    def test_a_page_is_planned_in_chunks_without_skipping_or_doubling_a_photo(self):
        patch = mock.patch.object(transfer_camera_move, "CHUNK", 2)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("CAMERA_PAGE", "PAGE"):
            page = mock.patch.object(transfer_cameras, name, 6)
            page.start()
            self.addCleanup(page.stop)
        for number in range(1, 14):
            self.add(number)
        _status, started = self.begin(self.camera())
        seen = []
        for _ in range(60):
            self.job()
            seen.append(len(self.planned()))
            if self.move(started["id"])[1]["state"] == "done":
                break
        self.assertEqual(self.planned(), [cameras.asset_id(number) for number in range(1, 14)])
        self.assertEqual(seen[:3], [2, 4, 6])
        self.assertEqual(self.move(started["id"])[1]["found"], 13)

    def test_a_tick_stops_starting_work_once_its_budget_is_used(self):
        patch = mock.patch.object(transfer_camera_move, "CHUNK", 1)
        patch.start()
        self.addCleanup(patch.stop)
        for number in range(1, 11):
            self.add(number)
        self.begin(self.camera())
        clock = self.clocked(1.0)
        self.job(budget=2.5, clock=clock)
        self.assertEqual(len(self.planned()), 3)
        self.job(budget=0.0, clock=clock)
        self.assertEqual(len(self.planned()), 4)

    def test_two_moves_share_one_ticks_budget(self):
        patch = mock.patch.object(transfer_camera_move, "CHUNK", 1)
        patch.start()
        self.addCleanup(patch.stop)
        for number in range(1, 7):
            self.add(number)
            self.add(number + 20, model="Compact C3")
        transfer_library.invalidate_library()
        first = self.begin(self.camera("Example DemoPhone 1"))[1]
        second = self.begin(self.camera("Example Compact C3"))[1]
        clock = self.clocked(1.0)
        self.job(budget=4.0, clock=clock)
        self.assertEqual((self.move(first["id"])[1]["found"], self.move(second["id"])[1]["found"]), (2, 2))


class ListingWhileListedTests(MoveCase):
    def test_camera_lists_between_the_ticks_of_a_move_being_listed_share_one_survey(self):
        patch = mock.patch.object(transfer_camera_move, "CHUNK", 1)
        patch.start()
        self.addCleanup(patch.stop)
        for number in range(1, 7):
            self.add(number)
        _status, started = self.begin(self.camera())
        self.job()
        self.assertEqual(self.cameras()[0], 200)
        with mock.patch.object(transfer_library.transfer_cameras, "survey", wraps=transfer_library.transfer_cameras.survey) as surveys:
            for _ in range(4):
                self.job()
                for _ in range(2):
                    self.assertEqual(self.cameras()[0], 200)
        self.assertEqual((self.move(started["id"])[1]["found"], surveys.call_count), (5, 0))

    def test_the_first_planned_page_of_a_move_still_drops_the_listing(self):
        for number in range(1, 4):
            self.add(number)
        self.begin(self.camera())
        self.assertTrue(transfer_library.LISTINGS.entries)
        self.job()
        self.assertEqual(transfer_library.LISTINGS.entries, {})


class SchedulerCadenceTests(MoveCase):
    def listed(self, full_size):
        photos = scaled(full_size)
        self.assertEqual((photos * PAGE, SCALED_PAGE // SCALED_CHUNK, SCALED_CHUNK * SCALED_READ_SECONDS), (full_size * SCALED_PAGE, PAGE // CHUNK, CHUNK * READ_SECONDS))
        for target, value, size in ((transfer_camera_move, "CHUNK", SCALED_CHUNK), (transfer_cameras, "CAMERA_PAGE", SCALED_PAGE), (transfer_cameras, "PAGE", SCALED_PAGE)):
            patch = mock.patch.object(target, value, size)
            patch.start()
            self.addCleanup(patch.stop)
        data = cameras.jpeg(size=(40, 30))
        for number in range(1, photos + 1):
            self.fake.add_asset(cameras.FakeAsset(cameras.asset_id(number), cameras.OWNER, data, f"IMG_{number}.JPG",
                                                  exif=cameras.exif("Example", "DemoPhone 1", f"2016-{number % 12 + 1:02d}-{number % 27 + 1:02d}")))
        self.fake.state.page_size = 1000
        transfer_library.invalidate_library()
        started = self.begin(self.camera())[1]
        wall = [0.0]
        spent = [0.0]
        real = transfer_view.start

        def reading(*args, **kwargs):
            spent[0] += SCALED_READ_SECONDS * len(args[4])
            return real(*args, **kwargs)

        scheduler = jobs.build(self.settings, self.engine)
        scheduler.jobs = {"transfers.camera_moves": scheduler.jobs["transfers.camera_moves"]}
        polls = 0
        with mock.patch.object(transfer_view, "start", reading), mock.patch.object(transfer_camera_move.time, "monotonic", lambda: spent[0]):
            while self.move(started["id"])[1]["state"] == "resolving" and polls < 2000:
                before = spent[0]
                scheduler.run_due(wall[0])
                scheduler.wait()
                wall[0] += max(jobs.SCHEDULER_POLL_SECONDS, spent[0] - before)
                polls += 1
        return self.move(started["id"])[1], wall[0]

    def test_a_six_thousand_photo_listing_completes_in_minutes_of_scheduled_time_through_the_scheduler(self):
        move, seconds = self.listed(6000)
        self.assertEqual((move["state"], move["found"]), ("done", scaled(6000)))
        self.assertLessEqual(seconds, 600.0)
        self.assertLessEqual(jobs.SCHEDULER_POLL_SECONDS, 5.0)

    def test_a_camera_of_over_ten_thousand_photos_is_listed_in_full_with_one_item_per_photo(self):
        move, seconds = self.listed(10500)
        self.assertEqual((move["state"], move["found"]), ("done", scaled(10500)))
        self.assertGreater(scaled(10500), transfer_cameras.MOST_WALKED_PAGES * SCALED_PAGE)
        self.assertLessEqual(seconds, 1200.0)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.execute(select(func.count(), func.count(TransferItem.source_asset_id.distinct())).select_from(TransferItem)).one(), (scaled(10500), scaled(10500)))


class WakeTests(MoveCase):
    def moves(self):
        with db.session(self.engine) as opened:
            return opened.execute(select(func.count()).select_from(TransferCameraMove)).scalar_one()

    def test_starting_a_camera_move_wakes_the_camera_move_job_once_the_move_is_saved(self):
        self.library()
        woken = []
        with mock.patch.object(handler.Handler, "wake", staticmethod(lambda name: woken.append((name, self.moves()))), create=True):
            self.assertEqual(self.begin(self.camera())[0], 201)
            self.assertEqual(self.begin(self.camera(), recipient=self.jo["id"])[0], 409)
        self.assertEqual(woken, [(jobs.CAMERA_MOVE_JOB, 1)])


class BusyCadenceTests(MoveCase):
    def scheduled(self, at):
        scheduler = jobs.build(self.settings, self.engine, now=at)
        scheduler.jobs = {name: scheduler.jobs[name] for name in (jobs.CAMERA_MOVE_JOB, jobs.TRANSFER_JOB)}
        scheduler.jobs[jobs.TRANSFER_JOB].next_due = float("inf")
        return scheduler

    def ran(self, scheduler, at):
        self.assertEqual(scheduler.run_due(at), [jobs.CAMERA_MOVE_JOB])
        scheduler.wait()
        return scheduler.jobs[jobs.CAMERA_MOVE_JOB].next_due, scheduler.jobs[jobs.TRANSFER_JOB].next_due

    def test_an_idle_camera_move_job_waits_its_long_interval_and_leaves_the_transfer_job_alone(self):
        at = utc_now().timestamp()
        self.assertEqual(self.ran(self.scheduled(at), at), (at + jobs.CAMERA_MOVE_TICK_SECONDS, float("inf")))

    def test_a_listing_move_keeps_the_camera_move_job_on_its_short_interval_and_brings_the_transfer_job_forward(self):
        self.library()
        at = utc_now().timestamp()
        scheduler = self.scheduled(at)
        self.assertEqual(self.begin(self.camera())[0], 201)
        self.assertEqual(self.ran(scheduler, at), (at + jobs.CAMERA_MOVE_BUSY_SECONDS, at + jobs.TRANSFER_BUSY_SECONDS))


class ChunkCrashTests(MoveCase):
    def test_a_crash_after_a_chunk_mid_page_leaves_a_consistent_move_that_finishes_without_a_skip_or_a_double(self):
        for target, value in ((transfer_camera_move, "CHUNK"), (transfer_cameras, "CAMERA_PAGE"), (transfer_cameras, "PAGE")):
            patch = mock.patch.object(target, value, 2 if value == "CHUNK" else 6)
            patch.start()
            self.addCleanup(patch.stop)
        for number in range(1, 7):
            self.add(number)
        started = self.begin(self.camera())[1]
        real = Session.commit
        calls = []

        def crashing(opened):
            calls.append(1)
            real(opened)
            if len(calls) == 1:
                raise Crash()

        with mock.patch.object(Session, "commit", crashing), self.assertRaises(Crash):
            self.job()
        with db.session(self.engine) as opened:
            row = opened.get(TransferCameraMove, started["id"])
            items = opened.execute(select(TransferItem)).scalars().all()
            self.assertEqual((row.transfer_id is not None, row.found, row.cursor, len(items), {item.transfer_id for item in items} == {row.transfer_id}), (True, 2, None, 2, True))
        self.job(times=30)
        self.assertEqual(self.planned(), [cameras.asset_id(number) for number in range(1, 7)])
        done = self.move(started["id"])[1]
        self.assertEqual((done["state"], done["found"], done["transfer"]["counts"]["total"]), ("done", 6, 6))

    def planned(self):
        with db.session(self.engine) as opened:
            return sorted(row.source_asset_id for row in opened.execute(select(TransferItem)).scalars())


class StableListingTests(MoveCase):
    def test_a_photo_trashed_between_pages_never_makes_the_listing_skip_another(self):
        self.small_pages()
        for number in range(1, 10):
            self.add(number)
        _status, started = self.begin(self.camera())
        self.job()
        newest = [asset for asset in self.fake.state.assets if asset.id in (cameras.asset_id(9), cameras.asset_id(8))]
        for asset in newest:
            asset.trashed = True
        transfer_library.invalidate_library()
        self.job(times=30)
        self.assertEqual(self.move(started["id"])[1]["state"], "done")
        with db.session(self.engine) as opened:
            planned = {row.source_asset_id for row in opened.execute(select(TransferItem)).scalars()}
        self.assertEqual(planned, {cameras.asset_id(number) for number in range(1, 10)})

    def test_a_photo_that_is_always_refused_does_not_keep_the_listing_from_settling_and_a_new_move_tries_it_again(self):
        self.add(1)
        self.fake.add_asset(cameras.FakeAsset(cameras.asset_id(2), cameras.OWNER, cameras.jpeg(), "IMG_2.JPG", live_video_id="bbbbbbbb-bbbb-4bbb-8bbb-000000000099",
                                              exif=cameras.exif("Example", "DemoPhone 1", "2016-03-05")))
        _status, started = self.begin(self.camera())
        self.job(times=10)
        done = self.move(started["id"])[1]
        self.assertEqual((done["state"], done["found"], done["reason"]), ("done", 2, None))
        self.assertEqual((done["transfer"]["counts"]["total"], done["transfer"]["counts"]["refused"]), (2, 1))
        with db.session(self.engine) as opened:
            first_transfer = opened.get(TransferCameraMove, started["id"]).transfer_id
        again = self.begin(self.camera())[1]
        self.job(times=10)
        retried = self.move(again["id"])[1]
        self.assertEqual((retried["state"], retried["found"]), ("done", 1))
        with db.session(self.engine) as opened:
            row = opened.execute(select(TransferItem).where(TransferItem.source_asset_id == cameras.asset_id(2))).scalar_one()
        self.assertEqual((row.state, row.transfer_id == first_transfer), ("refused", False))

    def test_a_camera_that_keeps_changing_stops_the_move_after_the_most_rounds(self):
        self.small_pages()
        self.add(1)
        _status, started = self.begin(self.camera())
        counter = [100]
        real = transfer_library.ImmichSource.id_page

        def growing(source, variants, since, until, cursor):
            if cursor is None:
                counter[0] += 1
                self.add(counter[0])
            return real(source, variants, since, until, cursor)

        with mock.patch.object(transfer_library.ImmichSource, "id_page", growing):
            self.job(times=300)
        stopped = self.move(started["id"])[1]
        self.assertEqual((stopped["state"], stopped["reason"]), ("failed", transfer_camera_move.NOT_SETTLED))

    def test_a_photo_whose_file_date_is_days_from_its_exif_date_is_still_in_the_days_picked(self):
        self.fake.add_asset(cameras.FakeAsset(cameras.asset_id(1), cameras.OWNER, cameras.jpeg(), "IMG_1.JPG", file_created_at="2016-03-25T10:00:00.000Z",
                                              exif=cameras.exif("Example", "DemoPhone 1", "2016-03-05")))
        _status, started = self.begin(self.camera(), since="2016-03-05", until="2016-03-05")
        self.job(times=4)
        self.assertEqual(self.move(started["id"])[1]["transfer"]["counts"]["total"], 1)
        shown = self.call("GET", f"/api/transfer/cameras/{self.camera()}/photos?from=2016-03-05&to=2016-03-05")[1]
        self.assertEqual((shown["total"], len(shown["photos"])), (1, 1))


class RecoverableMovesTests(MoveCase):
    def listed(self):
        return self.call("GET", "/api/transfer/moves")

    def test_a_move_still_listing_waiting_before_its_first_page_or_failed_can_be_found_again(self):
        self.add(1)
        self.add(2, model="Compact C3")
        self.add(3, model="Third Cam")
        transfer_library.invalidate_library()
        listing = self.begin(self.camera("Example DemoPhone 1"))[1]
        waiting = self.begin(self.camera("Example Compact C3"))[1]
        failed = self.begin(self.camera("Example Third Cam"))[1]
        with db.session(self.engine, writing=True) as opened:
            opened.get(TransferCameraMove, waiting["id"]).reason = "Waiting, will try again: Immich could not be reached"
            row = opened.get(TransferCameraMove, failed["id"])
            row.state, row.reason = "failed", "Immich answered 502"
        status, body = self.listed()
        self.assertEqual(status, 200)
        found = {move["id"]: move for move in body["moves"]}
        self.assertEqual((found[listing["id"]]["state"], found[listing["id"]]["recipient"]), ("resolving", "Sam Example"))
        self.assertEqual((found[waiting["id"]]["state"], found[waiting["id"]]["reason"]), ("resolving", "Waiting, will try again: Immich could not be reached"))
        self.assertEqual((found[failed["id"]]["state"], found[failed["id"]]["reason"]), ("failed", "Immich answered 502"))

    def test_the_list_carries_the_transfer_of_a_move_that_planned_a_page_and_none_before_the_first(self):
        self.small_pages()
        for number in range(1, 5):
            self.add(number)
        self.add(10, model="Compact C3")
        transfer_library.invalidate_library()
        planned = self.begin(self.camera("Example DemoPhone 1"))[1]
        self.job()
        waiting = self.begin(self.camera("Example Compact C3"))[1]
        with mock.patch.object(transfer_library.ImmichSource, "id_page", side_effect=immich.Unavailable("down")):
            self.job()
        found = {move["id"]: move for move in self.listed()[1]["moves"]}
        self.assertIsNotNone(found[planned["id"]]["transfer"])
        self.assertEqual(found[planned["id"]]["transfer"], self.move(planned["id"])[1]["transfer"]["id"])
        self.assertEqual((found[waiting["id"]]["state"], found[waiting["id"]]["transfer"]), ("resolving", None))

    def test_a_finished_move_an_old_failure_and_another_persons_move_are_not_listed(self):
        self.add(1)
        self.add(2, model="Compact C3")
        transfer_library.invalidate_library()
        done = self.begin(self.camera("Example DemoPhone 1"))[1]
        self.job(times=6)
        old = self.begin(self.camera("Example Compact C3"))[1]
        with db.session(self.engine, writing=True) as opened:
            row = opened.get(TransferCameraMove, old["id"])
            row.state, row.reason, row.updated_at = "failed", "old", 1.0
            opened.add(TransferCameraMove(source_person_id=self.sam["id"], target_person_id=self.jo["id"], camera_id="x", created_at=1.0, updated_at=utc_now().timestamp()))
        self.assertEqual(self.move(done["id"])[1]["state"], "done")
        self.assertEqual(self.listed()[1], {"moves": []})

    def test_the_list_needs_a_person(self):
        with db.session(self.engine, writing=True) as opened:
            opened.get(transfer_camera_move.Person, self.jo["id"]).email = "other@example.com"
        self.assertEqual(self.listed()[0], 409)


class BigCameraRangeTests(MoveCase):
    def test_a_one_day_range_on_a_camera_wider_than_the_walk_limit_is_counted_previewed_and_moved(self):
        self.small_pages()
        for number, year in enumerate(range(2008, 2018), 1):
            self.add(number, taken=f"{year}-05-05")
        self.fake.state.page_size = 2
        camera = self.camera()
        with mock.patch.object(transfer_cameras, "MOST_WALKED_PAGES", 1):
            status, body = self.call("GET", f"/api/transfer/cameras/{camera}/photos?from=2013-05-05&to=2013-05-05")
            wide = self.call("GET", f"/api/transfer/cameras/{camera}/photos?from=2008-01-01")
        self.assertEqual((status, body["total"], [photo["id"] for photo in body["photos"]]), (200, 1, [cameras.asset_id(6)]))
        self.assertEqual((wide[0], wide[1]["error"]), (409, transfer_cameras.TOO_WIDE))
        _status, started = self.begin(camera, since="2013-05-05", until="2013-05-05")
        self.job(times=10)
        self.assertEqual((self.move(started["id"])[1]["state"], self.move(started["id"])[1]["found"]), ("done", 1))


class BlankFieldTests(MoveCase):
    def test_a_photo_with_a_make_and_a_whitespace_only_model_is_counted_previewed_and_moved(self):
        self.add(1, model="DemoPhone 1")
        self.add(2, model="   ")
        self.add(3, make="  ", model="Lone Model")
        self.add(4, make="   ", model="  ")
        transfer_library.invalidate_library()
        listed = {found["label"]: found for found in self.cameras()[1]["cameras"]}
        self.assertEqual({label: found["count"] for label, found in listed.items()}, {"Example DemoPhone 1": 1, "Example": 1, "Lone Model": 1, "Unknown camera": 1})
        for label in ("Example", "Lone Model", "Unknown camera"):
            with self.subTest(label=label):
                body = self.call("GET", f"/api/transfer/cameras/{listed[label]['id']}/photos")[1]
                self.assertEqual((body["total"], len(body["photos"])), (1, 1))
                started = self.begin(listed[label]["id"])[1]
                self.job(times=6)
                done = self.move(started["id"])[1]
                self.assertEqual((done["state"], done["found"]), ("done", 1))


class SpacedFieldTests(MoveCase):
    def test_a_make_with_a_leading_space_and_a_model_with_a_doubled_space_are_counted_previewed_and_moved(self):
        self.add(1, make=" Example", model="Demo  Phone")
        self.add(2, make="Example", model="Demo Phone")
        transfer_library.invalidate_library()
        listed = self.cameras()[1]["cameras"]
        self.assertEqual([(found["label"], found["count"]) for found in listed], [("Example Demo Phone", 2)])
        body = self.call("GET", f"/api/transfer/cameras/{listed[0]['id']}/photos")[1]
        self.assertEqual((body["total"], len(body["photos"])), (2, 2))
        started = self.begin(listed[0]["id"])[1]
        self.job(times=6)
        done = self.move(started["id"])[1]
        self.assertEqual((done["state"], done["found"]), ("done", 2))


class UnknownCameraTests(MoveCase):
    def test_a_partners_photos_without_a_camera_do_not_inflate_the_unknown_camera(self):
        for number in (1, 2):
            self.add(number, make=None, model=None)
        for number in (3, 4):
            self.add(number, make=None, model=None, owner=cameras.OTHER)
            self.fake.state.shared.add(cameras.asset_id(number))
        self.fake.state.search_shared = True
        listed = self.cameras()[1]["cameras"]
        self.assertEqual([(found["label"], found["count"]) for found in listed], [("Unknown camera", 2)])


class EstimateTests(MoveCase):
    def test_a_partner_shared_camera_too_big_to_walk_is_marked_as_an_estimate(self):
        self.small_pages()
        for number in (1, 2, 3, 4, 5):
            self.add(number)
        self.add(6, owner=cameras.OTHER)
        self.fake.state.shared.add(cameras.asset_id(6))
        self.fake.state.search_shared = True
        with mock.patch.object(transfer_cameras, "MOST_WALKED_PAGES", 1):
            transfer_library.invalidate_library()
            listed = self.cameras()[1]["cameras"]
            body = self.call("GET", f"/api/transfer/cameras/{listed[0]['id']}/photos")[1]
        self.assertEqual((listed[0]["count"], listed[0]["estimate"], body["camera"]["estimate"]), (6, True, True))
        transfer_library.invalidate_library()
        listed = self.cameras()[1]["cameras"]
        self.assertEqual((listed[0]["count"], listed[0]["estimate"]), (5, False))


class TransientErrorTests(MoveCase):
    def test_a_database_error_leaves_the_move_pending_and_the_next_tick_carries_on(self):
        from sqlalchemy.exc import OperationalError
        self.add(1)
        started = self.begin(self.camera())[1]
        with mock.patch.object(transfer_camera_move, "advance", side_effect=OperationalError("x", {}, Exception("database is locked"))):
            self.job()
        self.assertEqual(self.move(started["id"])[1]["state"], "resolving")
        self.job(times=6)
        self.assertEqual(self.move(started["id"])[1]["state"], "done")


class ExtremeDaysTests(MoveCase):
    def test_a_day_outside_the_supported_years_is_refused_by_the_routes(self):
        self.add(1)
        camera = self.camera()
        for since, until in (("0001-01-01", ""), ("", "9999-12-31"), ("1899-12-31", ""), ("", "2201-01-01")):
            with self.subTest(since=since, until=until):
                self.assertEqual(self.begin(camera, since=since, until=until)[0], 400)
                query = "&".join(part for part in (f"from={since}" if since else "", f"to={until}" if until else "") if part)
                self.assertEqual(self.call("GET", f"/api/transfer/cameras/{camera}/photos?{query}")[0], 400)

    def test_one_move_that_raises_is_stopped_with_a_reason_and_the_others_carry_on(self):
        self.add(1)
        camera = self.camera()
        first = self.begin(camera)[1]
        real = transfer_camera_move.variants_of

        def broken(move):
            if move.id == first["id"]:
                raise RuntimeError("generated failure")
            return real(move)

        self.add(2, model="Compact C3")
        transfer_library.invalidate_library()
        other = self.begin(self.camera("Example Compact C3"))[1]
        with mock.patch.object(transfer_camera_move, "variants_of", broken):
            self.job(times=6)
        self.assertEqual(self.move(other["id"])[1]["state"], "done")
        stopped = self.move(first["id"])[1]
        self.assertEqual(stopped["state"], "failed")
        self.assertIn("unexpected", stopped["reason"])

    def test_a_range_over_more_pages_than_the_most_is_refused_with_a_message(self):
        self.small_pages()
        for number in range(1, 8):
            self.add(number)
        with mock.patch.object(transfer_cameras, "MOST_WALKED_PAGES", 1):
            status, body = self.call("GET", f"/api/transfer/cameras/{self.camera()}/photos?from=2016-03-01")
        self.assertEqual((status, body["error"]), (409, transfer_cameras.TOO_WIDE))


class SampleMissTests(MoveCase):
    def test_a_camera_that_has_a_count_but_no_sample_is_still_listed_and_movable(self):
        for number in range(1, 4):
            self.add(number)
        with mock.patch.object(transfer_cameras, "newest_and_first", return_value=([], None)):
            transfer_library.invalidate_library()
            listed = self.cameras()[1]["cameras"]
        self.assertEqual([(found["label"], found["count"], found["first"], found["samples"]) for found in listed], [("Example DemoPhone 1", 3, "", [])])
        started = self.begin(listed[0]["id"])[1]
        self.job()
        self.assertEqual(self.move(started["id"])[1]["transfer"]["counts"]["total"], 3)


class ScopedCountTests(MoveCase):
    def test_external_offline_and_trashed_photos_of_the_same_camera_are_not_counted(self):
        self.add(1)
        self.add(2)
        self.add(3, library_id="lib-external")
        self.add(4, offline=True)
        self.add(5, trashed=True)
        self.add(6, owner=cameras.OTHER)
        listed = self.cameras()[1]["cameras"]
        self.assertEqual([(found["label"], found["count"]) for found in listed], [("Example DemoPhone 1", 2)])
        shown = self.call("GET", f"/api/transfer/cameras/{listed[0]['id']}/photos")[1]
        self.assertEqual((shown["total"], len(shown["photos"])), (2, 2))


class StatusPollTests(MoveCase):
    def linked(self, rows):
        with db.session(self.engine, writing=True) as opened:
            made = Transfer(source_person_id=self.jo["id"], target_person_id=self.sam["id"], created_at=NOW, updated_at=NOW)
            opened.add(made)
            opened.flush()
            for state, reason in rows:
                opened.add(TransferItem(transfer_id=made.id, source_person_id=self.jo["id"], source_asset_id=str(uuid.uuid4()), source_sha1="1" * 40, state=state, reason=reason,
                                        created_at=NOW, updated_at=NOW))
            move = TransferCameraMove(source_person_id=self.jo["id"], target_person_id=self.sam["id"], camera_id="c", state="done", transfer_id=made.id, created_at=NOW, updated_at=NOW)
            opened.add(move)
            opened.flush()
            return move.id, made.id

    def test_the_status_poll_runs_the_same_number_of_statements_for_five_photos_and_for_two_thousand_and_fewer_than_the_detail(self):
        small, _ = self.linked([("planned", None)] * 5)
        large, large_transfer = self.linked([("refused", f"reason {number}") for number in range(2000)])
        with Statements(self.engine) as few:
            self.move(small)
        with Statements(self.engine) as many:
            body = self.move(large)[1]
        with Statements(self.engine) as detail:
            self.call("GET", f"/api/transfer/transfers/{large_transfer}")
        self.assertEqual(body["transfer"]["counts"]["refused"], 2000)
        self.assertEqual(few.count, many.count)
        self.assertLess(many.count, detail.count)


class FailurePathTests(MoveCase):
    def setUp(self):
        super().setUp()
        self.add(1)
        self.camera_id = self.camera()
        self.started = self.begin(self.camera_id)[1]

    def stopped(self):
        return self.move(self.started["id"])[1]

    def test_an_immich_that_is_down_leaves_the_move_for_the_next_tick(self):
        with mock.patch.object(transfer_library.ImmichSource, "id_page", side_effect=immich.Unavailable("Immich could not be reached")):
            self.job()
        stopped = self.stopped()
        self.assertEqual((stopped["state"], stopped["reason"]), ("resolving", "Waiting, will try again: Immich could not be reached"))

    def test_a_move_that_cannot_continue_for_a_day_stops_with_the_reason(self):
        start = utc_now().timestamp()
        with mock.patch.object(transfer_library.ImmichSource, "id_page", side_effect=immich.Unavailable("Immich could not be reached")):
            for at in (start, start + transfer_camera_move.GIVE_UP_SECONDS - 5, start + transfer_camera_move.GIVE_UP_SECONDS + 5):
                with db.session(self.engine) as opened:
                    transfer_camera_move.run_all(opened, self.settings, at, immich.Client.at(self.settings))
                if at != start + transfer_camera_move.GIVE_UP_SECONDS + 5:
                    self.assertEqual(self.stopped()["state"], "resolving")
        stopped = self.stopped()
        self.assertEqual(stopped["state"], "failed")
        self.assertIn("gave up after a day", stopped["reason"])

    def test_a_progress_that_follows_a_wait_clears_the_waiting_reason(self):
        with mock.patch.object(transfer_library.ImmichSource, "id_page", side_effect=immich.Unavailable("down")):
            self.job()
        self.job(times=6)
        self.assertEqual((self.stopped()["state"], self.stopped()["reason"]), ("done", None))

    def test_a_key_that_is_no_longer_usable_leaves_the_move_for_the_next_tick(self):
        with mock.patch.object(transfer_library, "open_source", side_effect=transfer_library.NotReady("no_key", "no key")):
            self.job()
        self.assertEqual(self.stopped()["state"], "resolving")

    def test_a_refusal_from_immich_while_listing_stops_the_move_with_its_reason(self):
        with mock.patch.object(transfer_library.ImmichSource, "id_page", side_effect=immich.ImmichFailed("Immich answered 502")):
            self.job()
        stopped = self.stopped()
        self.assertEqual((stopped["state"], stopped["reason"]), ("failed", "Immich answered 502"))

    def test_a_refusal_from_immich_while_planning_stops_the_move_with_its_reason(self):
        with mock.patch.object(transfer_view, "start", side_effect=immich.ImmichFailed("Immich answered 502")):
            self.job()
        self.assertEqual(self.stopped()["reason"], "Immich answered 502")

    def test_a_receiver_that_is_not_ready_is_tried_again(self):
        with mock.patch.object(transfer_view, "start", side_effect=transfer_view.CannotStart(transfer_view.NOT_READY, "not ready")):
            self.job()
        self.assertEqual(self.stopped()["state"], "resolving")

    def test_a_move_that_is_already_over_is_left_alone(self):
        self.job(times=6)
        before = self.stopped()
        self.job()
        self.assertEqual(self.stopped(), before)

    def test_the_other_routes_say_what_is_wrong(self):
        self.assertEqual(self.call("GET", "/api/transfer/cameras/nope/photos?from=2016-13-01")[0], 400)
        with mock.patch.object(transfer_library, "open_source", side_effect=transfer_library.NotReady("no_key", "no key")):
            self.assertEqual(self.call("POST", f"/api/transfer/cameras/{self.camera_id}/hide")[0], 409)
            self.assertEqual(self.begin(self.camera_id)[0], 409)
        self.fake.mode("down")
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{self.camera_id}/hide")[0], 503)
        self.assertEqual(self.begin(self.camera_id)[0], 503)
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{self.camera_id}/move", {"recipient": 1, "since": "2016-02-30", "until": ""})[0], 400)
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{self.camera_id}/move", {"recipient": 1, "since": 5, "until": ""})[0], 400)


class HiddenCameraTests(MoveCase):
    def setUp(self):
        super().setUp()
        self.library()

    def test_hiding_removes_a_camera_from_the_list_and_lists_it_as_hidden_until_it_is_shown(self):
        camera = self.camera()
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{camera}/hide")[1], {"hidden": True})
        body = self.cameras()[1]
        self.assertNotIn(camera, [found["id"] for found in body["cameras"]])
        self.assertEqual([(found["id"], found["label"], found["count"]) for found in body["hidden"]], [(camera, "Example DemoPhone 1", 3)])
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{camera}/hide")[0], 200)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.execute(select(func.count()).select_from(TransferHiddenCamera)).scalar_one(), 1)
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{camera}/show")[1], {"hidden": False})
        body = self.cameras()[1]
        self.assertIn(camera, [found["id"] for found in body["cameras"]])
        self.assertEqual(body["hidden"], [])

    def test_a_hidden_camera_is_still_checked_and_can_still_be_moved(self):
        camera = self.camera()
        self.call("POST", f"/api/transfer/cameras/{camera}/hide")
        self.assertEqual(self.call("GET", f"/api/transfer/cameras/{camera}/photos")[0], 200)
        started = self.begin(camera)[1]
        self.job()
        self.assertEqual(self.move(started["id"])[1]["transfer"]["counts"]["total"], 3)

    def test_hiding_is_per_person_and_a_camera_that_is_not_in_the_library_cannot_be_hidden(self):
        camera = self.camera()
        self.call("POST", f"/api/transfer/cameras/{camera}/hide")
        with db.session(self.engine) as opened:
            sam = opened.get(transfer_camera_move.Person, self.sam["id"])
            self.assertEqual(transfer_camera_move.hidden_ids(opened, sam), frozenset())
        self.assertEqual(self.call("POST", "/api/transfer/cameras/nope/hide")[0], 404)
        self.assertEqual(self.call("POST", "/api/transfer/cameras/nope/show")[0], 404)

    def test_hiding_checks_the_camera_against_the_listing_held_and_otherwise_its_shape_without_reading_the_library(self):
        camera = self.camera()
        absent = "0123456789abcdef"
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{absent}/hide")[0], 404)
        transfer_library.invalidate_library()
        with mock.patch.object(transfer_library.transfer_cameras, "survey") as surveys:
            for wanted, status in ((camera, 200), ("unknown", 200), (absent, 200), ("0123456789ABCDEF", 404), ("0123456789abcde", 404), ("nope", 404)):
                with self.subTest(wanted=wanted):
                    self.assertEqual(self.call("POST", f"/api/transfer/cameras/{wanted}/hide")[0], status)
                    self.assertEqual(self.call("POST", f"/api/transfer/cameras/{wanted}/show")[0], status)
        self.assertEqual(surveys.call_count, 0)
        self.assertEqual(self.cameras()[1]["hidden"], [])

    def test_hiding_still_checks_the_key_with_immich_when_the_listing_is_held(self):
        camera = self.camera()
        self.fake.mode("401")
        status, body = self.call("POST", f"/api/transfer/cameras/{camera}/hide")
        self.assertEqual((status, set(body)), (502, {"error"}))
        self.fake.mode("down")
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{camera}/show")[0], 503)

    def test_a_hidden_camera_that_has_left_the_library_is_not_listed(self):
        camera = self.camera()
        self.call("POST", f"/api/transfer/cameras/{camera}/hide")
        for asset in self.fake.state.assets:
            asset.trashed = True
        transfer_library.invalidate_library()
        self.assertEqual(self.cameras()[1]["hidden"], [])


if __name__ == "__main__":
    unittest.main()
