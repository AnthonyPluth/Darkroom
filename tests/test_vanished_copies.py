import json
import unittest
from unittest import mock

from sqlalchemy import select, update

from darkroom.domain import hold_resolutions, holds, managed_ingest
from darkroom.domain.ingest import finish_export, hold_readback, vanished_copies
from darkroom.providers import immich
from darkroom.storage.models import Event, ManagedImportReceipt
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_hold_automatic import Duplicates
from tests.test_managed_ingest import KEY, SECRET
from tests.test_offset_release import NAME

VANISHED = json.dumps({"kind": "not_visible"}, sort_keys=True)


class VanishedCopyTests(Duplicates, unittest.TestCase):
    def unusable(self, facts=VANISHED, gone=True):
        world, export, asset, receipt = self.held()
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt.id).values(metadata_hold="unusable", hold_facts=facts))
        world.opened.commit()
        if gone:
            world.fake.state.assets.remove(asset)
        return world, export, asset, receipt.id

    def run_step(self, world, at=NOW + 120):
        start = len(world.fake.requests())
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            counts = vanished_copies.apply(world.opened, world.settings, at, world.tools)
        world.opened.expire_all()
        return counts, world.fake.requests()[start:]

    def state(self, world, receipt_id):
        world.opened.expire_all()
        receipt = world.opened.get(ManagedImportReceipt, receipt_id)
        return receipt.metadata_hold, json.loads(receipt.hold_facts)

    def vanished_events(self, world):
        return [tuple(row) for row in world.opened.execute(select(Event.subject, Event.detail).where(Event.type == vanished_copies.EVENT)).all()]

    def test_a_copy_immich_no_longer_has_is_declined_by_the_tick_and_never_sent_again(self):
        world, export, _asset, receipt_id = self.unusable()
        self.assertEqual([row["hold"] for row in holds.listing(world.opened, None, None, None, NOW)[0]], ["unusable"])
        before = world.files()
        start = len(world.fake.requests())
        with mock.patch.object(hold_readback.time, "sleep"), no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            finish_export.finish_ready(world.opened, world.settings, NOW + 120, world.tools)
            finish_export.finish_ready(world.opened, world.settings, NOW + 240, world.tools)
        world.opened.expire_all()
        requests = world.fake.requests()[start:]
        self.assertEqual(self.state(world, receipt_id), (managed_ingest.DECLINED, {"kind": "not_visible"}))
        self.assertEqual(self.vanished_events(world), [(f"receipt {receipt_id}", vanished_copies.TEXT)])
        self.assertEqual(holds.listing(world.opened, None, None, None, NOW + 300), ([], 0))
        self.assertIsNotNone(world.alert(f"managed:held:{export.id}").closed)
        self.assertEqual(vanished_copies.due(world.opened), [])
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertEqual((world.files(), world.fake.state.assets), (before, []))
        with self.assertRaises(hold_resolutions.Conflict):
            hold_resolutions.resolve(world.opened, receipt_id, "recheck", None, None, 1, NOW + 300)
        world.opened.rollback()

    def test_a_definite_not_found_is_declined_and_the_key_is_checked_before_and_after(self):
        for name, intercept in (("not readable (400)", None),
                                ("not found (404)", lambda method, path, slug: 404 if method == "GET" and path.startswith("/api/assets/") else None)):
            with self.subTest(name):
                world, _, _asset, receipt_id = self.unusable()
                world.fake.state.intercept = intercept
                counts, requests = self.run_step(world)
                self.assertEqual((counts["declined"], self.state(world, receipt_id)[0]), (1, managed_ingest.DECLINED))
                paths = [path for _, path in requests]
                self.assertEqual(paths.count("/api/users/me"), 2)
                self.assertLess(paths.index("/api/users/me"), next(index for index, path in enumerate(paths) if path.startswith("/api/assets/")))
                self.assertEqual(paths[-2:], ["/api/users/me", "/api/api-keys/me"])

    def test_an_outage_a_refused_key_or_a_server_error_clears_nothing(self):
        assets = lambda status: lambda method, path, slug: status if method == "GET" and path.startswith("/api/assets/") else None
        keys = lambda status: lambda method, path, slug: status if path in ("/api/users/me", "/api/api-keys/me") else None
        after = lambda status: (lambda seen: lambda method, path, slug: (seen.append(path) or (status if path == "/api/users/me" and len([p for p in seen if p == "/api/users/me"]) > 1 else None)))([])
        cases = (("Immich down", "down", None), ("Immich answers 500", "500", None), ("the key is refused", "401", None),
                 ("the asset read fails with 500", "ok", assets(500)), ("the asset read is refused with 401", "ok", assets(401)),
                 ("the asset read is refused with 403", "ok", assets(403)), ("another 4xx", "ok", assets(410)),
                 ("the key check is forbidden", "ok", keys(403)), ("the key fails after the read", "ok", after(401)))
        for name, mode, intercept in cases:
            with self.subTest(name):
                world, _, _asset, receipt_id = self.unusable()
                before = world.files()
                world.fake.mode(mode)
                world.fake.state.intercept = intercept
                counts, _ = self.run_step(world)
                self.assertEqual((counts["declined"], counts["unconfirmed"]), (0, 1))
                self.assertEqual(self.state(world, receipt_id), ("unusable", {"kind": "not_visible"}))
                self.assertEqual((self.vanished_events(world), world.files()), ([], before))
                world.fake.mode("ok")
                world.fake.state.intercept = None
                counts, _ = self.run_step(world, NOW + 240)
                self.assertEqual(self.state(world, receipt_id)[0], managed_ingest.DECLINED)

    def test_a_timeout_clears_nothing(self):
        world, _, _asset, receipt_id = self.unusable()
        with mock.patch.object(immich.ManagedReader, "custody", side_effect=immich.Unavailable("Immich could not be reached (TimeoutError)")):
            counts, _ = self.run_step(world)
        self.assertEqual((counts["unconfirmed"], self.state(world, receipt_id)[0]), (1, "unusable"))

    def test_a_copy_immich_shows_again_another_kind_an_owners_open_decision_or_a_live_photo_half_is_left_as_it_is(self):
        for name in ("shown again", "another kind", "open decision", "a Live Photo half"):
            with self.subTest(name):
                world, _, _asset, receipt_id = self.unusable(json.dumps({"kind": "offline"}) if name == "another kind" else VANISHED,
                                                             gone=name != "shown again")
                if name == "open decision":
                    hold_resolutions.resolve(world.opened, receipt_id, "skip", None, None, 1, NOW + 50)
                if name == "a Live Photo half":
                    world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(compound_key="live:other"))
                world.opened.commit()
                counts, requests = self.run_step(world)
                self.assertEqual(counts["declined"], 0)
                self.assertEqual(self.state(world, receipt_id)[0], "unusable")
                self.assertEqual(self.vanished_events(world), [])
                if name != "shown again":
                    self.assertEqual(requests, [])

    def test_a_receipt_that_changed_while_immich_was_read_is_not_declined(self):
        world, _, _asset, receipt_id = self.unusable()
        real = vanished_copies.gone

        def changed_meanwhile(reader, asset_id):
            found = real(reader, asset_id)
            with world.engine.begin() as connection:
                connection.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(updated_at=NOW + 999))
            return found
        with mock.patch.object(vanished_copies, "gone", side_effect=changed_meanwhile):
            counts, _ = self.run_step(world)
        self.assertEqual((counts["moved"], self.state(world, receipt_id)[0]), (1, "unusable"))
        self.assertEqual(vanished_copies.decline(world.opened, receipt_id + 1, ("x", None, 0.0), NOW), False)

    def test_an_unbound_owner_is_left_and_a_waiting_receipt_rests_after_an_unconfirmed_try(self):
        world, _, _asset, receipt_id = self.unusable()
        with mock.patch.object(vanished_copies, "bound", return_value=None):
            counts, requests = self.run_step(world)
        self.assertEqual((counts["not_bound"], requests), (1, []))
        rest = finish_export.tick_steps.Rest()
        world.fake.mode("500")
        first = vanished_copies.apply(world.opened, world.settings, NOW + 120, world.tools, rest=rest)
        second = vanished_copies.apply(world.opened, world.settings, NOW + 130, world.tools, rest=rest)
        self.assertEqual((first["unconfirmed"], second["resting"]), (1, 1))
        world.fake.mode("ok")
        step = finish_export.tick_steps.Step("vanished copies", 0.0)
        third = vanished_copies.apply(world.opened, world.settings, NOW + 99999, world.tools, step, rest)
        self.assertEqual((third["not_reached"], self.state(world, receipt_id)[0]), (1, "unusable"))
