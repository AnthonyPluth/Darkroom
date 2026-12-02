import unittest
from unittest import mock

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from darkroom.domain import transfer_camera_move, transfer_cameras, transfer_engine, transfer_library, transfer_view
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Transfer, TransferCameraMove, TransferHiddenCamera, TransferItem
from tests import test_transfer_cameras as cameras
from tests.test_transfer_start import NO_PAUSE, NOW, StartCase

SMALL = 2


class MoveCase(StartCase):
    def setUp(self):
        super().setUp()
        transfer_library.invalidate_library()

    def camera(self, label="Example DemoPhone 1"):
        return next(found["id"] for found in self.cameras()[1]["cameras"] if found["label"] == label)

    def begin(self, camera, since="", until="", recipient=None):
        wanted = self.sam["id"] if recipient is None else recipient
        return self.call("POST", f"/api/transfer/cameras/{camera}/move", {"recipient": wanted, "since": since, "until": until})

    def job(self, times=1):
        for step in range(times):
            with db.session(self.engine) as opened:
                transfer_camera_move.run_all(opened, self.settings, NOW + step, immich.Client.at(self.settings))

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
        self.job(times=2)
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
        self.job(times=4)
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
            transfer_engine.run_all(opened, self.settings, NOW, immich.Client.at(self.settings), NO_PAUSE)
        self.assertEqual(set(self.states()), {"planned"})
        self.assertEqual(self.deletes(), [])
        self.job(times=2)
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
        self.job(times=3)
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
        self.job(times=3)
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

    def test_a_camera_that_vanished_fails_the_move_and_keeps_what_was_planned(self):
        self.small_pages()
        for number in range(1, 5):
            self.add(number)
        _status, started = self.begin(self.camera())
        self.job()
        for asset in list(self.fake.state.assets):
            asset.trashed = True
        transfer_library.invalidate_library()
        self.job()
        failed = self.move(started["id"])[1]
        self.assertEqual((failed["state"], failed["reason"]), ("failed", transfer_camera_move.NO_CAMERA))
        self.assertEqual(len(self.states()), 2)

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
                raise RuntimeError("crash after the page was planned")

        with mock.patch.object(Session, "commit", crashing), self.assertRaises(RuntimeError):
            self.job()
        with db.session(self.engine) as opened:
            row = opened.get(TransferCameraMove, started["id"])
            self.assertEqual((row.transfer_id is not None, row.found, row.cursor is not None, row.state), (True, 2, True, "resolving"))
            self.assertEqual(len(self.states()), 2)
        with db.session(self.engine) as opened:
            transfer_engine.run_all(opened, self.settings, NOW, immich.Client.at(self.settings), NO_PAUSE)
        self.assertEqual(set(self.states()), {"planned"})
        self.job(times=3)
        self.assertEqual((len(self.states()), self.move(started["id"])[1]["state"]), (5, "done"))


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


class FailurePathTests(MoveCase):
    def setUp(self):
        super().setUp()
        self.add(1)
        self.camera_id = self.camera()
        self.started = self.begin(self.camera_id)[1]

    def stopped(self):
        return self.move(self.started["id"])[1]

    def test_an_immich_that_is_down_leaves_the_move_for_the_next_tick(self):
        with mock.patch.object(transfer_library.ImmichSource, "cameras", side_effect=immich.Unavailable("down")):
            self.job()
        self.assertEqual(self.stopped()["state"], "resolving")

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
        self.job()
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

    def test_a_hidden_camera_that_has_left_the_library_is_not_listed(self):
        camera = self.camera()
        self.call("POST", f"/api/transfer/cameras/{camera}/hide")
        for asset in self.fake.state.assets:
            asset.trashed = True
        transfer_library.invalidate_library()
        self.assertEqual(self.cameras()[1]["hidden"], [])


if __name__ == "__main__":
    unittest.main()
