import io

from PIL import Image
from sqlalchemy.orm import Session

from darkroom.domain import run_requests, thumbs
from darkroom.server import routes
from darkroom.storage.models import ManagedAssetVersion, ManagedBackfillItem, MediaItem, TakeoutEntry
from darkroom.storage.paths import Photos
from tests.fixtures import media as fixtures
from tests.privacy import no_leaks
from tests.shared import fetch
from tests.test_exceptions_list import ExceptionsOfEveryKindWorld
from tests.test_managed_holds import ASSET, BACKFILL_NAME, ENTRY_NAME, OWNER, SHA1

SECRET = "generated-secret-original-canary.jpg"


class ExceptionThumbTests(ExceptionsOfEveryKindWorld):
    def setUp(self):
        super().setUp()
        self.root = Photos(self.settings.photos_root)
        with Session(self.engine) as opened:
            opened.get(TakeoutEntry, 10).held_path = "_inbox/jo/held/export-1/10.jpg"
            opened.commit()
        self.files = {
            ("hold", 1): fixtures.make_jpeg(self.root.staging("jo", "export-1").joinpath(*ENTRY_NAME.split("/")), colour=(10, 200, 10)),
            ("hold", 4): fixtures.make_jpeg(self.root.root / "jo" / "google-only" / BACKFILL_NAME, colour=(10, 10, 200)),
            ("backfill", 1): fixtures.make_jpeg(self.root.root / "jo" / "google-only" / "generated-backfill-canary-2.jpg", colour=(200, 200, 10)),
            ("part_entry", 10): fixtures.make_jpeg(self.root.held("jo", "export-1") / "10.jpg", colour=(200, 10, 200)),
        }

    def picture(self, kind, number):
        status, headers, body = fetch(self.base, "GET", f"/api/exceptions/{kind}/{number}/thumb")
        self.replies.append(body)
        return status, headers, body

    def test_the_route_needs_a_signed_in_session(self):
        found = routes.find("GET", "/api/exceptions/hold/1/thumb")
        self.assertIsNotNone(found)
        self.assertEqual((found.path, found.auth), ("/api/exceptions/{kind}/{id}/thumb", "session"))

    def test_each_kind_is_drawn_from_its_own_copy_through_the_thumbnail_cache(self):
        for kind, number in (("hold", 1), ("hold", 4), ("backfill", 1), ("pixel", 1), ("part_entry", 10)):
            with self.subTest(kind=kind, number=number):
                status, headers, body = self.picture(kind, number)
                self.assertEqual((status, headers["Content-Type"], headers["X-Content-Type-Options"]), (200, "image/jpeg", "nosniff"))
                self.assertNotEqual(body, thumbs.placeholder())
                self.assertEqual(Image.open(io.BytesIO(body)).size, (64, 48))
        self.assertEqual(self.picture("backfill", 1)[2], self.picture("pixel", 1)[2])
        self.assertTrue(list(self.root.thumbs("jo").iterdir()))

    def test_a_photo_with_no_copy_to_draw_from_gets_the_placeholder_tile(self):
        for path in self.files.values():
            path.unlink()
        for kind, number in (("hold", 1), ("hold", 3), ("hold", 4), ("review", 2), ("backfill", 1), ("backfill", 3), ("pixel", 4), ("part_entry", 10)):
            with self.subTest(kind=kind, number=number):
                self.assertEqual(self.picture(kind, number)[::2], (200, thumbs.placeholder()))

    def test_a_copy_swapped_for_a_link_to_another_photo_gets_the_placeholder_tile(self):
        secret = fixtures.make_jpeg(self.root.root / "jo" / "originals" / SECRET, make="SecretMake")
        for key in (("hold", 1), ("part_entry", 10)):
            self.files[key].unlink()
            self.files[key].symlink_to(secret)
            with self.subTest(key=key):
                self.assertEqual(self.picture(*key)[::2], (200, thumbs.placeholder()))

    def test_every_listed_backfill_pixel_and_part_entry_row_has_a_thumbnail_and_no_other_row_does(self):
        fixtures.make_jpeg(self.root.root / "jo" / "google-only" / "generated-backfill-canary-20.jpg", colour=(10, 120, 120))
        with Session(self.engine) as opened:
            for number in (20, 21):
                opened.add(MediaItem(id=number, person_id=1, source="takeout", path=f"jo/google-only/generated-backfill-canary-{number}.jpg", sha1=SHA1, bytes=5,
                                     indexed_at=1.0))
            opened.add(ManagedAssetVersion(id=1, person_id=1, owner_id=OWNER, asset_id=ASSET, sha1=SHA1, bytes=5, kind="IMAGE", metadata_snapshot="{}", seen_at=1.0))
            opened.flush()
            opened.add_all([ManagedBackfillItem(id=10, person_id=1, item_id=20, outcome="mapped", reason="no_source_account", version_id=1, checked_at=39.0, since=39.0),
                            ManagedBackfillItem(id=11, person_id=1, item_id=21, outcome="mapped", version_id=1, checked_at=40.0, since=40.0)])
            opened.commit()
        listed = {(row["kind"], row["id"]) for state in ("needs_you", "on_it") for row in self.listed(f"?state={state}&grouped=0")["rows"]}
        self.assertIn(("backfill", 10), listed)
        for kind, number in (("backfill", 1), ("backfill", 10), ("backfill", 11), ("backfill", 4), ("pixel", 1), ("pixel", 2), ("pixel", 3), ("part_entry", 10),
                             ("part_entry", 11)):
            with self.subTest(kind=kind, number=number):
                status, _, body = self.picture(kind, number)
                self.assertEqual(status, 200 if (kind, number) in listed else 404)
        status, _, body = self.picture("backfill", 10)
        self.assertNotEqual(body, thumbs.placeholder())

    def test_every_row_the_list_shows_in_either_state_has_a_thumbnail(self):
        with Session(self.engine) as opened:
            for number in (20, 21):
                opened.add(MediaItem(id=number, person_id=1, source="phone", path=f"jo/originals/generated-backfill-canary-{number}.jpg", sha1=SHA1, bytes=5, indexed_at=1.0))
            opened.add(ManagedAssetVersion(id=1, person_id=1, owner_id=OWNER, asset_id=ASSET, sha1=SHA1, bytes=5, kind="IMAGE", metadata_snapshot="{}", seen_at=1.0))
            opened.flush()
            opened.add_all([ManagedBackfillItem(id=10, person_id=1, item_id=20, outcome="mapped", reason="no_source_account", version_id=1, checked_at=39.0, since=39.0),
                            ManagedBackfillItem(id=11, person_id=1, item_id=21, outcome="mapped", reason="pixel_refused", version_id=1, checked_at=40.0, since=40.0)])
            opened.commit()
        rows = [(row["kind"], row["id"]) for state in ("needs_you", "on_it") for row in self.listed(f"?state={state}&grouped=0")["rows"]]
        self.assertEqual({kind for kind, _ in rows}, {"hold", "review", "backfill", "pixel", "part_entry"})
        for kind, number in rows:
            with self.subTest(kind=kind, number=number):
                self.assertEqual(self.picture(kind, number)[0], 200)

    def test_an_unknown_kind_or_item_is_not_found_without_naming_any_photo(self):
        with no_leaks(self, ENTRY_NAME, BACKFILL_NAME, str(self.root.root), replies=self.replies):
            for kind, number in (("hold", 999), ("hold", "x"), ("review", 999), ("backfill", 999), ("pixel", 999), ("part_entry", 999), ("other", 1),
                                 ("hold", 8), ("pixel", 9)):
                with self.subTest(kind=kind, number=number):
                    status, _, body = self.picture(kind, number)
                    self.assertEqual((status, body), (404, b'{"error": "no such exception"}'))

    def test_a_backfill_photo_left_out_or_run_and_then_finished_keeps_its_thumbnail_for_its_detail(self):
        self.assertEqual(self.picture("backfill", 1)[0], 200)
        self.assertEqual(fetch(self.base, "POST", "/api/exceptions/backfill/3/leave-out")[0], 200)
        self.assertEqual(self.picture("backfill", 3)[0], 200)
        with Session(self.engine) as opened:
            made, _ = run_requests.queue(opened, "backfill", 1, None, 9.0)
            run_requests.start(opened, made.id, 10.0)
            run_requests.finish(opened, made.id, "done", "backfill", "unchanged", "Backfill: tried again; nothing left to send.", 11.0)
            row = opened.get(ManagedBackfillItem, 1)
            row.outcome, row.reason = "declined", None
            opened.commit()
        self.assertNotIn(("backfill", 1), {(row["kind"], row["id"]) for state in ("needs_you", "on_it") for row in self.listed(f"?state={state}&grouped=0")["rows"]})
        status, _, body = self.picture("backfill", 1)
        self.assertEqual(status, 200)
        self.assertNotEqual(body, thumbs.placeholder())
