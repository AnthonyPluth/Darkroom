import dataclasses
import unittest
from unittest import mock

from darkroom.domain import immich_reconcile, immich_watch
from darkroom.providers import immich
from darkroom.storage.models import ImmichAsset, ManagedImportIntent, ManagedImportReceipt, Person
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_immich_reconcile import SECRET, ReconcileCase


def stamp(at):
    return immich_reconcile.stamp(at)


class WatchTests(ReconcileCase):
    def setUp(self):
        super().setUp()
        self.watch = immich_watch.Watch()
        self.client = immich.Client.at(self.settings)

    def look(self, at, settings=None):
        return self.watch.look(self.world.opened, settings or self.settings, self.client, at)

    def searches(self):
        return self.world.fake.state.searches

    def test_nothing_updated_since_the_last_reconcile_asks_for_none(self):
        self.photo()
        self.run_it(at=NOW)
        before = self.searches()
        self.assertFalse(self.look(NOW + 120))
        self.assertEqual(self.searches() - before, 1)

    def test_an_asset_updated_after_the_last_reconciled_instant_asks_for_a_reconcile(self):
        self.run_it(at=NOW)
        self.photo(updated_at=stamp(NOW + 10))
        self.assertTrue(self.look(NOW + 120))

    def test_an_asset_updated_within_the_reconciles_margin_waits_for_a_later_look(self):
        self.run_it(at=NOW)
        self.photo(updated_at=stamp(NOW + 100))
        before = self.searches()
        self.assertFalse(self.look(NOW - 10))
        self.assertEqual(self.searches(), before)
        self.assertFalse(self.look(NOW + 120))
        self.assertTrue(self.look(NOW + 100 + immich_reconcile.MARGIN_SECONDS))

    def test_a_window_is_asked_about_once_until_a_reconcile_moves_past_it(self):
        self.run_it(at=NOW)
        self.photo(updated_at=stamp(NOW + 10))
        self.assertTrue(self.look(NOW + 120))
        before = self.searches()
        self.assertFalse(self.look(NOW + 180))
        self.assertEqual(self.searches(), before)
        self.run_it(at=NOW + 200)
        self.assertFalse(self.look(NOW + 260))
        self.photo(updated_at=stamp(NOW + 210))
        self.assertTrue(self.look(NOW + 320))

    def test_a_person_never_reconciled_or_without_a_key_is_not_asked_about(self):
        self.photo(updated_at=stamp(NOW + 10))
        before = self.searches()
        self.assertFalse(self.look(NOW + 120))
        self.assertEqual(self.searches(), before)
        self.run_it(at=NOW)
        self.photo(updated_at=stamp(NOW + 20))
        jo = self.world.opened.get(Person, self.jo.id)
        jo.immich_api_key_sealed = None
        self.world.opened.commit()
        before = self.searches()
        self.assertFalse(self.look(NOW + 120))
        self.assertEqual(self.searches(), before)

    def test_an_update_of_an_asset_darkroom_already_holds_or_uploaded_itself_asks_for_none(self):
        stored = self.photo()
        self.run_it(at=NOW)
        stored.updated_at = stamp(NOW + 10)
        self.assertFalse(self.look(NOW + 120))
        own = self.photo(updated_at=stamp(NOW + 20), metadata=())
        intent = ManagedImportIntent(person_id=self.jo.id, owner_id="u-jo", kind="backfill", resource_manifest="[]", created_at=NOW)
        self.world.opened.add(intent)
        self.world.opened.flush()
        self.world.opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key="r1", compound_key="r1", source_sha1="0" * 40, expected_bytes=1,
                                                   expected_metadata="{}", updated_at=NOW, state="returned", asset_id=own.id, upload_outcome="created"))
        self.world.opened.commit()
        self.assertFalse(self.look(NOW + 120))
        waiting = self.photo(updated_at=stamp(NOW + 30))
        self.world.opened.add(ImmichAsset(person_id=self.jo.id, asset_id=waiting.id, kind="photo", status="waiting", sha1="0" * 40, seen_at=NOW))
        self.world.opened.commit()
        self.assertEqual(self.look(NOW + 120), {self.jo.id})

    def test_more_updated_assets_than_one_page_asks_for_a_reconcile_without_reading_further(self):
        held = [self.photo() for _ in range(3)]
        self.run_it(at=NOW)
        for asset in held:
            asset.updated_at = stamp(NOW + 10)
        before = self.searches()
        with mock.patch.object(immich_watch, "PAGE", 2):
            self.assertEqual(self.look(NOW + 120), {self.jo.id})
        self.assertEqual(self.searches() - before, 1)

    def test_a_failing_immich_or_an_unreadable_key_asks_for_nothing_and_logs_nothing(self):
        self.run_it(at=NOW)
        self.photo(updated_at=stamp(NOW + 10), name="CANARY_WATCH_NAME.JPG")
        with no_leaks(self, "CANARY_WATCH", SECRET, self.world.fake.url), mock.patch.object(immich_watch.monitoring, "log") as logged:
            self.world.fake.state.mode = "500"
            self.assertFalse(self.look(NOW + 120))
            self.world.fake.state.mode = "401"
            self.assertFalse(self.look(NOW + 120))
            self.world.fake.state.mode = "ok"
            self.assertFalse(self.look(NOW + 120, dataclasses.replace(self.settings, secret_key="another-secret")))
            self.assertFalse(self.look(NOW + 120, dataclasses.replace(self.settings, secret_key="")))
        logged.assert_not_called()
        self.assertTrue(self.look(NOW + 120))

    def test_a_look_ends_its_read_before_it_asks_immich(self):
        self.run_it(at=NOW)
        self.photo(updated_at=stamp(NOW + 10))
        seen = []
        real = immich.Client.updated_ids

        def watched(client, key, since, until, size):
            seen.append(self.world.opened.in_transaction())
            return real(client, key, since, until, size)

        with mock.patch.object(immich.Client, "updated_ids", watched):
            self.assertTrue(self.look(NOW + 120))
        self.assertEqual(seen, [False])


class ProviderTests(unittest.TestCase):
    def test_the_look_is_one_search_for_a_page_of_assets_updated_in_the_window(self):
        client = immich.Client("http://127.0.0.1:1", "admin")
        for reply, expected in (({"assets": {"items": [{"id": "a"}, {"id": "b"}], "nextCursor": "2"}}, (["a", "b"], True)),
                                ({"assets": {"items": [], "nextCursor": None}}, ([], False))):
            with self.subTest(expected=expected), mock.patch.object(immich.Client, "call", return_value=reply) as called:
                self.assertEqual(client.updated_ids("k", "2026-01-01T00:00:00.000Z", "2026-01-01T00:01:00.000Z", 50), expected)
            called.assert_called_once_with("POST", "/api/search/metadata", key="k",
                                           body={"filter": {"updatedAt": {"gte": "2026-01-01T00:00:00.000Z", "lte": "2026-01-01T00:01:00.000Z"}}, "size": 50})

    def test_an_answer_without_its_assets_or_ids_is_refused(self):
        client = immich.Client("http://127.0.0.1:1", "admin")
        for reply in ({}, {"assets": {"items": "no"}}, [], None, {"assets": {"items": [{"id": ""}]}}, {"assets": {"items": [{}]}}):
            with self.subTest(reply=reply), mock.patch.object(immich.Client, "call", return_value=reply), self.assertRaises(immich.ImmichFailed):
                client.updated_ids("k", "2026-01-01T00:00:00.000Z", "2026-01-01T00:01:00.000Z", 50)


if __name__ == "__main__":
    unittest.main()
