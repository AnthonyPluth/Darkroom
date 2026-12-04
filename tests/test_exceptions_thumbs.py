import io

from PIL import Image
from sqlalchemy.orm import Session

from darkroom.domain import thumbs
from darkroom.server import routes
from darkroom.storage.models import TakeoutEntry
from darkroom.storage.paths import Photos
from tests.fixtures import media as fixtures
from tests.privacy import no_leaks
from tests.shared import fetch
from tests.test_exceptions_list import ExceptionsOfEveryKindWorld
from tests.test_managed_holds import BACKFILL_NAME, ENTRY_NAME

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
        for kind, number in (("hold", 1), ("hold", 3), ("hold", 4), ("review", 2), ("backfill", 1), ("backfill", 3), ("pixel", 4), ("part_entry", 10),
                             ("part_entry", 11)):
            with self.subTest(kind=kind, number=number):
                self.assertEqual(self.picture(kind, number)[::2], (200, thumbs.placeholder()))

    def test_a_copy_swapped_for_a_link_to_another_photo_gets_the_placeholder_tile(self):
        secret = fixtures.make_jpeg(self.root.root / "jo" / "originals" / SECRET, make="SecretMake")
        for key in (("hold", 1), ("part_entry", 10)):
            self.files[key].unlink()
            self.files[key].symlink_to(secret)
            with self.subTest(key=key):
                self.assertEqual(self.picture(*key)[::2], (200, thumbs.placeholder()))

    def test_an_unknown_kind_or_item_is_not_found_without_naming_any_photo(self):
        with no_leaks(self, ENTRY_NAME, BACKFILL_NAME, str(self.root.root), replies=self.replies):
            for kind, number in (("hold", 999), ("hold", "x"), ("review", 999), ("backfill", 999), ("pixel", 999), ("part_entry", 999), ("other", 1),
                                 ("hold", 8), ("pixel", 9)):
                with self.subTest(kind=kind, number=number):
                    status, _, body = self.picture(kind, number)
                    self.assertEqual((status, body), (404, b'{"error": "no such exception"}'))
