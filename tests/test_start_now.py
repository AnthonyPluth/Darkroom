import dataclasses
import threading
import unittest
from unittest import mock

from sqlalchemy import func, select, update

from darkroom import config
from darkroom.domain import managed_backfill_command, transport
from darkroom.domain.ingest import run
from darkroom.providers import syncthing
from darkroom.server import jobs
from darkroom.server.job_names import IMPORT_JOB, PIXEL_TEND_JOB, SYNCTHING_RECONCILE_JOB
from darkroom.storage import db
from darkroom.storage.models import Export, ImportRun, Person, Pixel
from tests.api_world import ApiCase
from tests.fakes.syncthing import FakeSyncthing
from tests.import_world import NOW, imported_world
from tests.shared import fetch, impatient_engine, private_socket_folder, settings_from, start_server
from tests.test_immich_controls_api import ControlsCase

FIRST_DEVICE = syncthing.device_id_of_certificate(b"made-up certificate of the first pixel in the start now tests")
SECOND_DEVICE = syncthing.device_id_of_certificate(b"made-up certificate of the second pixel in the start now tests")
OWN_DEVICE = syncthing.device_id_of_certificate(b"made-up certificate of darkroom in the start now tests")
SHARE_AND_PLACE = [SYNCTHING_RECONCILE_JOB, PIXEL_TEND_JOB]


class Presses:
    def __init__(self, test, engine, committed):
        self.engine, self.committed = impatient_engine(test, engine, 0.1), committed
        self.woken, self.backfills, self.saw = [], [], []

    def look(self):
        with db.session(self.engine, writing=True) as opened:
            self.saw.append(self.committed(opened))

    def wake(self, name):
        self.look()
        self.woken.append(name)

    def backfill(self, people, requests=()):
        self.look()
        self.backfills.append((set(people), set(requests)))

    def taken(self):
        found = self.woken, self.backfills, self.saw
        self.woken, self.backfills, self.saw = [], [], []
        return found


def pressed(test, committed):
    presses = Presses(test, test.engine, committed)
    test.base, test.settings = start_server(test, test.settings, test.engine, wake=presses.wake, backfill=presses.backfill)
    return presses


class BackfillTests(ControlsCase):
    def setUp(self):
        super().setUp()
        self.quiet_base = self.base
        self.presses = pressed(self, lambda opened: dict(opened.execute(select(Person.id, Person.managed_backfill)).all()))
        self.jo = self.keyed()
        self.person("Sam")

    def test_turning_it_on_asks_for_that_persons_backfill_alone_once_it_is_saved(self):
        status, reply = self.backfill(self.jo, on=True)
        self.assertEqual(status, 200)
        woken, asked, saw = self.presses.taken()
        self.assertEqual((woken, asked), ([], [({self.jo["id"]}, set())]))
        self.assertEqual(saw[0][self.jo["id"]], "on")
        self.assertIn(managed_backfill_command.STARTED_NOTE, reply["notes"])
        self.assertNotIn(managed_backfill_command.ON_NOTE, reply["notes"])

    def test_turning_it_on_again_off_or_off_again_starts_nothing(self):
        self.backfill(self.jo, on=True)
        self.presses.taken()
        for on, note in ((True, managed_backfill_command.ALREADY.format(state="on")), (False, managed_backfill_command.OFF_NOTE),
                         (False, managed_backfill_command.ALREADY.format(state="off"))):
            with self.subTest(on=on, note=note):
                status, reply = self.backfill(self.jo, on=on)
                self.assertEqual((status, reply["notes"][0]), (200, note))
                self.assertEqual(self.presses.taken(), ([], [], []))

    def test_a_refusal_or_a_bad_request_starts_nothing(self):
        sam = self.person("Kai")
        self.assertEqual(self.backfill(sam, on=True)[0], 409)
        self.fake.mode("401")
        self.assertEqual(self.backfill(self.jo, on=True)[0], 409)
        self.assertEqual(self.backfill(self.jo)[0], 400)
        self.assertEqual(self.call("POST", "/api/people/9999/managed-backfill", {"on": True})[0], 404)
        self.assertEqual(self.presses.taken(), ([], [], []))

    def test_without_a_scheduler_it_is_turned_on_and_the_note_names_the_next_tick(self):
        self.base = self.quiet_base
        status, reply = self.backfill(self.jo, on=True)
        self.assertEqual((status, reply["person"]["backfill"]["on"]), (200, True))
        self.assertIn(managed_backfill_command.ON_NOTE, reply["notes"])
        self.assertNotIn(managed_backfill_command.STARTED_NOTE, reply["notes"])


class PixelFolderLimitTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.quiet_base = self.base
        self.presses = pressed(self, lambda opened: jobs.stored_settings.stored_values(opened.get_bind()).get("pixel_folder_cap_gb"))

    def change(self, **values):
        return self.call("POST", "/api/settings", values)[0]

    def test_a_new_limit_starts_the_pixel_job_once_it_is_saved(self):
        for limit in (70, 20):
            with self.subTest(limit=limit):
                self.assertEqual(self.change(pixel_folder_cap_gb=limit), 200)
                woken, asked, saw = self.presses.taken()
                self.assertEqual((woken, asked), ([PIXEL_TEND_JOB], []))
                self.assertIn(str(limit), str(saw))

    def test_the_same_limit_another_setting_or_a_refused_value_starts_nothing(self):
        self.assertEqual(self.change(pixel_folder_cap_gb=50), 200)
        self.assertEqual(self.change(import_stall_minutes=60, assistants_act=True, alerts_off=["pixel_held"]), 200)
        self.assertEqual(self.change(pixel_folder_cap_gb=0), 400)
        self.assertEqual(self.change(), 400)
        self.assertEqual(self.presses.taken(), ([], [], []))

    def test_without_a_scheduler_the_limit_is_saved(self):
        self.base = self.quiet_base
        self.assertEqual(self.change(pixel_folder_cap_gb=70), 200)


class RetryImportTests(unittest.TestCase):
    def setUp(self):
        self.world = imported_world(self, ("start-now",), lambda built: built.hand_dropped().id)
        self.settings = dataclasses.replace(settings_from(DARKROOM_ALLOW_NO_AUTH="1", DARKROOM_PUBLIC_URL="http://127.0.0.1"),
                                            photos_root=self.world.settings.photos_root, data_dir=self.world.settings.data_dir,
                                            immich_url=self.world.settings.immich_url, immich_admin_key=self.world.settings.immich_admin_key)
        self.engine, self.export_id = self.world.engine, self.world.built
        self.presses = pressed(self, lambda opened: (opened.get(Export, self.export_id).stage,
                                                     opened.scalar(select(func.count(ImportRun.id)).where(ImportRun.status == "queued"))))

    def retry(self, export_id=None):
        status, _, _ = fetch(self.base, "POST", f"/api/exports/{export_id or self.export_id}/import", {"Content-Type": "application/json", "Origin": self.base}, b"{}")
        return status

    def import_now(self):
        run.run_waiting(self.world.reopen(), self.settings, NOW, self.world.tools)

    def test_a_retried_import_starts_the_import_job_once_it_is_queued(self):
        self.assertEqual(self.retry(), 202)
        self.assertEqual(self.presses.taken(), ([IMPORT_JOB], [], [("queued", 0)]))

    def test_retried_failed_items_start_the_import_job_once_they_are_queued(self):
        self.retry()
        self.import_now()
        self.presses.taken()
        with db.session(self.engine) as opened:
            opened.execute(update(ImportRun).values(failed=1))
        with mock.patch.object(run, "staging_of", return_value=self.world.photos.root):
            self.assertEqual(self.retry(), 202)
        self.assertEqual(self.presses.taken(), ([IMPORT_JOB], [], [("unpacked", 1)]))

    def test_presses_while_an_import_runs_lead_to_one_more_run_after_it(self):
        scheduler = jobs.Scheduler()
        release, started, ran = threading.Event(), threading.Event(), []
        self.addCleanup(release.set)

        def importing(now):
            ran.append(now)
            started.set()
            release.wait(30)
        scheduler.every(IMPORT_JOB, 3600, importing)
        self.base, self.settings = start_server(self, self.settings, self.engine, wake=scheduler.wake)
        self.assertEqual(scheduler.run_due(0), [IMPORT_JOB])
        self.assertTrue(started.wait(5))
        self.assertEqual([self.retry() for _ in range(3)], [202] * 3)
        self.assertEqual(scheduler.run_due(10), [])
        release.set()
        scheduler.wait(5)
        self.assertEqual(scheduler.run_due(20), [IMPORT_JOB])
        scheduler.wait(5)
        self.assertEqual((scheduler.run_due(30), ran), ([], [0, 20]))

    def test_an_import_that_is_refused_starts_nothing(self):
        self.assertEqual(self.retry(999), 404)
        with db.session(self.engine) as opened:
            opened.execute(update(Export).values(status="announced"))
        self.assertEqual(self.retry(), 409)
        self.assertEqual(self.presses.taken(), ([], [], []))


class PixelTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.quiet_base = self.base
        self.presses = pressed(self, lambda opened: [tuple(row) for row in opened.execute(select(Pixel.name, Pixel.syncthing_device_id).order_by(Pixel.id))])
        self.jo, self.sam = self.person("Jo"), self.person("Sam")
        self.google = self.account(self.jo["id"])
        self.added = self.pixel(self.google["id"], syncthing_device_id=FIRST_DEVICE)

    def edit(self, **fields):
        return self.call("PATCH", f"/api/pixels/{self.added['id']}", fields)[0]

    def test_an_added_pixel_is_shared_and_placed_once_it_is_saved(self):
        saved = [("Pixel A", FIRST_DEVICE)]
        self.assertEqual(self.presses.taken(), (SHARE_AND_PLACE, [], [saved, saved]))

    def test_a_changed_device_account_or_people_is_shared_and_placed_once(self):
        other = self.account(self.sam["id"], "sam.photos@example.test")
        self.presses.taken()
        for fields in ({"syncthing_device_id": SECOND_DEVICE}, {"people_ids": [self.jo["id"], self.sam["id"]]}, {"google_account_id": other["id"]},
                       {"syncthing_device_id": None}):
            with self.subTest(fields=fields):
                self.assertEqual(self.edit(**fields), 200)
                self.assertEqual(self.presses.taken()[0], SHARE_AND_PLACE)

    def test_a_rename_or_the_same_values_again_start_nothing(self):
        self.presses.taken()
        self.assertEqual(self.edit(name="Kitchen Pixel"), 200)
        self.assertEqual(self.edit(name="Kitchen Pixel", syncthing_device_id=FIRST_DEVICE, google_account_id=self.google["id"], people_ids=[self.jo["id"]]), 200)
        self.assertEqual(self.presses.taken(), ([], [], []))

    def test_a_deleted_pixel_is_taken_out_of_syncthing_at_once(self):
        self.presses.taken()
        self.assertEqual(self.call("DELETE", f"/api/pixels/{self.added['id']}")[0], 200)
        self.assertEqual(self.presses.taken(), (SHARE_AND_PLACE, [], [[], []]))

    def test_a_released_folder_is_shared_again_at_once_and_a_second_release_starts_nothing(self):
        self.presses.taken()
        path = f"/api/pixels/{self.added['id']}/release-folder"
        self.assertEqual(self.call("POST", path, {"confirmed": True})[0], 409)
        with db.session(self.engine, writing=True) as opened:
            transport.hold_removed(opened, self.added["id"], 5.0)
        self.assertEqual(self.call("POST", path, {"confirmed": False})[0], 400)
        self.assertEqual(self.presses.taken(), ([], [], []))
        self.assertEqual(self.call("POST", path, {"confirmed": True})[0], 200)
        self.assertEqual(self.presses.taken()[0], SHARE_AND_PLACE)
        self.assertEqual(self.call("POST", path, {"confirmed": True})[0], 409)
        self.assertEqual(self.presses.taken(), ([], [], []))

    def test_every_refusal_starts_nothing(self):
        self.pixel(self.google["id"], "Pixel B", syncthing_device_id=SECOND_DEVICE)
        self.presses.taken()
        new = {"name": "Pixel C", "google_account_id": self.google["id"]}
        for method, path, body, status in (
                ("PATCH", f"/api/pixels/{self.added['id']}", {"syncthing_device_id": SECOND_DEVICE}, 409),
                ("PATCH", f"/api/pixels/{self.added['id']}", {"syncthing_device_id": "nonsense"}, 400),
                ("PATCH", f"/api/pixels/{self.added['id']}", {"google_account_id": 999}, 404),
                ("PATCH", "/api/pixels/999", {"syncthing_device_id": None}, 404),
                ("POST", "/api/pixels", {**new, "syncthing_device_id": SECOND_DEVICE}, 409),
                ("POST", "/api/pixels", {**new, "people_ids": []}, 400),
                ("DELETE", "/api/pixels/999", None, 404)):
            with self.subTest(method=method, body=body):
                self.assertEqual(self.call(method, path, body)[0], status)
        self.assertEqual(self.presses.taken(), ([], [], []))

    def test_without_a_scheduler_a_pixel_is_still_added_changed_and_deleted(self):
        self.base = self.quiet_base
        added = self.pixel(self.google["id"], "Pixel B")
        self.assertEqual(self.call("PATCH", f"/api/pixels/{added['id']}", {"syncthing_device_id": SECOND_DEVICE})[0], 200)
        self.assertEqual(self.call("DELETE", f"/api/pixels/{added['id']}")[0], 200)
        self.assertEqual(self.presses.taken()[0], SHARE_AND_PLACE)


class PairingTests(ApiCase):
    def setUp(self):
        super().setUp()
        folder = private_socket_folder(self)
        self.fake = FakeSyncthing(self, "start-now-syncthing-key-0123456789", OWN_DEVICE, str(folder / "st.sock"))
        self.fake.pending = {FIRST_DEVICE: {"name": "Jo's Pixel", "address": "tcp://192.0.2.7:22000", "time": "2026-11-16T10:00:00Z"}}
        patched = mock.patch.object(config, "SYNCTHING_SOCKET", folder / "st.sock")
        patched.start()
        self.addCleanup(patched.stop)
        self.settings = dataclasses.replace(self.settings, syncthing_key="start-now-syncthing-key-0123456789")
        self.presses = pressed(self, lambda opened: list(opened.scalars(select(Pixel.syncthing_device_id))))
        self.added = self.pixel(self.account(self.person("Jo")["id"])["id"])
        self.presses.taken()

    def pair(self, **body):
        return self.call("POST", f"/api/pixels/{self.added['id']}/pair", body)[0]

    def test_a_paired_pixel_is_shared_and_placed_once_it_is_saved(self):
        self.assertEqual(self.pair(device_id=FIRST_DEVICE, confirmed=False), 400)
        self.assertEqual(self.pair(device_id=SECOND_DEVICE, confirmed=True), 409)
        self.assertEqual(self.presses.taken(), ([], [], []))
        self.assertEqual(self.pair(device_id=FIRST_DEVICE, confirmed=True), 200)
        self.assertEqual(self.presses.taken(), (SHARE_AND_PLACE, [], [[FIRST_DEVICE], [FIRST_DEVICE]]))


if __name__ == "__main__":
    unittest.main()
