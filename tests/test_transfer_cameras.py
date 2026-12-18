import io
import json
import tempfile
import threading
import time
import unittest
from datetime import UTC, date, datetime
from unittest import mock

from PIL import Image
from sqlalchemy import MetaData, func, select

from darkroom import config, oidc
from darkroom.domain import demo, enrich_gate, transfer_cameras, transfer_library
from darkroom.providers import immich
from darkroom.server import auth, routes
from darkroom.server.common import Principal
from darkroom.storage import db, secretbox
from darkroom.storage.models import AuthSession, Person, User
from tests.api_world import ApiCase
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
from tests.privacy import no_leaks
from tests.shared import add_person, fetch, settings_from

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
KEY = "transfer-person-key-canary-0123456789"
OTHER_KEY = "transfer-other-key-canary-0123456789"
SECRET_NAME = "IMG_9999-other-person-canary.JPG"
GRANTS = ("asset.download", "asset.read", "asset.statistics", "server.about", "user.read")
EMAIL = "jo@example.com"
FILES = tuple(f"IMG_{4100 + number}.JPG" for number in range(1, 12))


def jpeg(colour=(200, 120, 40), size=(800, 600)):
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, "JPEG")
    return out.getvalue()


def asset_id(number):
    return f"aaaaaaaa-aaaa-4aaa-8aaa-{number:012d}"


def exif(make, model, taken):
    found = {"dateTimeOriginal": f"{taken}T10:30:00.000Z"}
    if make:
        found["make"] = make
    if model:
        found["model"] = model
    return found


class TransferCase(ApiCase):
    sign_in_env: dict[str, str] = {}

    def setUp(self):
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", KEY), FakePerson("sam", OTHER, "lib-sam", OTHER_KEY)]).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.version, self.fake.state.permissions = "v3.4.1", GRANTS
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        transfer_library.invalidate_library()
        self.addCleanup(transfer_library.invalidate_library)
        self.extra_env = {"DARKROOM_DATA_DIR": data.name, "IMMICH_URL": self.fake.url, "IMMICH_ADMIN_KEY": "admin-key", **self.sign_in_env}
        super().setUp()

    def add(self, number, owner=OWNER, name=None, make="Example", model="DemoPhone 1", taken="2016-03-05", kind="IMAGE", **extra):
        return self.fake.add_asset(FakeAsset(asset_id(number), owner, jpeg(), name or f"IMG_{4100 + number}.JPG", kind=kind,
                                             exif=exif(make, model, taken), **extra))

    def library(self):
        self.add(1)
        self.add(2, taken="2016-04-05")
        self.add(3, taken="2016-05-05")
        self.add(4, make="Example", model="Compact C3", taken="2015-09-02")
        self.add(5, make=None, model=None, taken="2016-11-20")
        self.add(6, make=None, model=None, taken="2016-11-21")
        self.add(7, make="Example", model="DemoPhone 1", taken="2016-06-05", kind="VIDEO")
        self.add(8, make="Example", model="DemoPhone 1", taken="2016-06-05", trashed=True)
        self.add(9, owner=OTHER, name=SECRET_NAME, make="Stranger", model="Secret Cam", taken="2016-03-06")

    def person_signed_in(self, name="Jo", email=EMAIL, key=KEY, user=OWNER):
        made = self.person(name, email=email, immich_user_id=user, immich_api_key=key) if key else self.person(name, email=email)
        with db.session(self.engine, writing=True) as opened:
            opened.merge(User(sub=email, email=email, email_verified=True))
        patch = mock.patch.object(auth, "LOCAL_OWNER", Principal("session", email, email, name, ()))
        patch.start()
        self.addCleanup(patch.stop)
        return made

    def cameras(self):
        return self.call("GET", "/api/transfer/cameras")

    def thumb(self, wanted):
        status, headers, data = fetch(self.base, "GET", f"/api/transfer/photos/{wanted}/thumb")
        self.replies.append(data)
        return status, headers, data

    def row_counts(self):
        meta = MetaData()
        with self.engine.connect() as connection:
            meta.reflect(connection)
            return {table.name: connection.execute(select(func.count()).select_from(table)).scalar_one() for table in meta.sorted_tables}


class CameraListTests(TransferCase):
    def test_cameras_are_grouped_by_make_and_model_with_counts_and_an_unknown_group(self):
        self.person_signed_in()
        self.library()
        status, body = self.cameras()
        self.assertEqual(status, 200)
        self.assertEqual((body["ready"], body["code"], body["reason"], body["hidden"]), (True, None, None, []))
        self.assertEqual([(camera["label"], camera["count"]) for camera in body["cameras"]],
                         [("Example DemoPhone 1", 3), ("Unknown camera", 2), ("Example Compact C3", 1)])
        first = body["cameras"][0]
        self.assertEqual((first["first"], first["last"]), ("2016-03-05", "2016-05-05"))
        self.assertEqual(first["samples"], [asset_id(3), asset_id(2), asset_id(1)])
        self.assertEqual(len({camera["id"] for camera in body["cameras"]}), 3)

    def test_a_camera_with_a_make_but_no_model_is_named_by_its_make_and_one_with_neither_is_unknown(self):
        self.person_signed_in()
        self.add(1, make="Example", model=None)
        self.add(2, make=None, model="Lone Model")
        self.add(3, make=None, model=None)
        self.fake.add_asset(FakeAsset(asset_id(4), OWNER, jpeg(), "IMG_4104.JPG"))
        labels = sorted(camera["label"] for camera in self.cameras()[1]["cameras"])
        self.assertEqual(labels, ["Example", "Lone Model", "Unknown camera"])
        self.assertEqual(next(camera["count"] for camera in self.cameras()[1]["cameras"] if camera["label"] == "Unknown camera"), 2)

    def test_a_model_that_starts_with_its_make_is_not_repeated(self):
        self.assertEqual(transfer_cameras.camera_label("Example", "Example Cam 2"), "Example Cam 2")
        self.assertEqual(transfer_cameras.camera_label("  Example ", " Cam   2 "), "Example Cam 2")
        self.assertEqual(transfer_cameras.camera_id("EXAMPLE", "cam 2"), transfer_cameras.camera_id("Example", "Cam 2"))
        self.assertEqual(transfer_cameras.camera_id(None, ""), transfer_cameras.UNKNOWN_ID)

    def test_videos_trashed_photos_and_other_peoples_photos_are_not_listed(self):
        self.person_signed_in()
        self.library()
        listed = self.cameras()[1]
        self.assertNotIn("Secret Cam", str(listed))
        self.assertEqual(sum(camera["count"] for camera in listed["cameras"]), 6)

    def test_an_empty_library_lists_no_cameras(self):
        self.person_signed_in()
        self.assertEqual(self.cameras()[1]["cameras"], [])

    def test_recipients_are_the_other_people_who_have_an_immich_key(self):
        jo = self.person_signed_in()
        sam = self.person("Sam Example", email="sam@example.com", immich_user_id=OTHER, immich_api_key=OTHER_KEY)
        self.person("Kit Example")
        body = self.cameras()[1]
        self.assertEqual(body["recipients"], [{"id": sam["id"], "name": "Sam Example"}])
        self.assertNotIn(jo["id"], [found["id"] for found in body["recipients"]])

    def test_a_library_of_any_size_is_counted_without_paging_through_it(self):
        self.person_signed_in()
        for number in range(1, 121):
            self.add(number)
        marked = len(self.fake.requests())
        body = self.cameras()[1]
        self.assertEqual(body["cameras"][0]["count"], 120)
        sent = self.fake.requests()[marked:]
        self.assertLess(len(sent), 30)
        self.assertEqual(len([found for found in sent if found == ("POST", "/api/search/metadata")]), 2)

    def test_the_survey_reads_its_counts_from_immich_several_at_once(self):
        self.person_signed_in()
        self.library()
        meeting = threading.Barrier(2, timeout=5)
        waited = []
        lock = threading.Lock()
        real = immich.ManagedReader.camera_count

        def counting(reader, narrowed):
            with lock:
                first_two = len(waited) < 2
                waited.append(narrowed)
            if first_two:
                meeting.wait()
            return real(reader, narrowed)

        with mock.patch.object(immich.ManagedReader, "camera_count", counting):
            status, body = self.cameras()
        self.assertEqual(status, 200, body)
        self.assertGreater(len(waited), 2)

    def test_reading_several_at_once_lists_the_same_cameras_as_one_at_a_time(self):
        self.person_signed_in()
        self.library()
        self.add(10, make="Other", model="Other X1", taken="2014-01-02")
        self.add(11, make="Other", model=None, taken="2013-01-02")
        self.add(12, make=None, model="Loose L", taken="2012-01-02")
        together = self.cameras()[1]
        transfer_library.invalidate_library()
        with mock.patch.object(transfer_cameras, "SURVEY_AT_ONCE", 1):
            alone = self.cameras()[1]
        self.assertEqual(together, alone)
        self.assertEqual(len(together["cameras"]), 6)

    def test_a_failed_read_among_several_at_once_fails_the_list_and_caches_nothing(self):
        self.person_signed_in()
        self.library()
        real = immich.ManagedReader.camera_count
        calls = []
        lock = threading.Lock()

        def failing(reader, narrowed):
            with lock:
                calls.append(narrowed)
                third = len(calls) == 3
            if third:
                raise immich.Unavailable("Immich could not be reached")
            return real(reader, narrowed)

        with mock.patch.object(immich.ManagedReader, "camera_count", failing):
            self.assertEqual(self.cameras()[0], 503)
        self.assertEqual(transfer_library.LISTINGS.entries, {})
        self.assertEqual(self.cameras()[0], 200)

    def test_nothing_is_written_to_immich_or_the_database(self):
        self.person_signed_in()
        self.library()
        before = self.row_counts()
        marked = len(self.fake.requests())
        self.cameras()
        camera = self.cameras()[1]["cameras"][0]["id"]
        self.call("GET", f"/api/transfer/cameras/{camera}/photos")
        self.thumb(asset_id(1))
        self.assertEqual(self.row_counts(), before)
        sent = self.fake.requests()[marked:]
        self.assertTrue(sent)
        self.assertEqual({(method, path) for method, path in sent if method != "GET" and not path.startswith("/api/search/")}, set())
        self.assertEqual({method for method, _ in sent}, {"GET", "POST"})
        self.assertEqual({path for method, path in sent if method == "POST"}, {"/api/search/metadata", "/api/search/statistics", "/api/search/random"})

    def test_the_camera_list_is_never_another_persons_and_leaks_no_key_or_photo(self):
        self.person_signed_in()
        self.library()
        with no_leaks(self, KEY, OTHER_KEY, SECRET_NAME, "Secret Cam", database=self.engine, replies=self.replies):
            self.cameras()
            camera = self.cameras()[1]["cameras"][0]["id"]
            self.call("GET", f"/api/transfer/cameras/{camera}/photos")
            self.thumb(asset_id(9))
            self.thumb(asset_id(1))


class NotReadyTests(TransferCase):
    def test_a_sign_in_that_matches_no_person_is_not_ready(self):
        status, body = self.cameras()
        self.assertEqual(status, 200)
        self.assertEqual((body["ready"], body["code"], body["cameras"], body["recipients"]), (False, "no_person", [], []))
        self.assertEqual(body["reason"], transfer_library.NO_PERSON)
        self.assertEqual(self.fake.requests(), [])

    def test_a_person_without_an_immich_key_is_not_ready(self):
        self.person_signed_in(key=None)
        status, body = self.cameras()
        self.assertEqual((status, body["ready"], body["code"], body["reason"]), (200, False, "no_key", transfer_library.NO_KEY))
        self.assertEqual(self.fake.requests(), [])

    def test_the_photo_routes_refuse_a_person_who_is_not_ready(self):
        self.person_signed_in(key=None)
        self.assertEqual(self.call("GET", "/api/transfer/cameras/unknown/photos"), (409, {"error": transfer_library.NO_KEY}))
        self.assertEqual(self.call("GET", f"/api/transfer/photos/{asset_id(1)}/thumb"), (409, {"error": transfer_library.NO_KEY}))

    def test_a_sign_in_that_matches_no_person_cannot_read_photos(self):
        self.assertEqual(self.call("GET", f"/api/transfer/photos/{asset_id(1)}/thumb"), (409, {"error": transfer_library.NO_PERSON}))
        self.assertEqual(self.fake.requests(), [])

    def test_an_unverified_email_matches_no_person(self):
        self.person_signed_in()
        with db.session(self.engine, writing=True) as opened:
            opened.get(User, EMAIL).email_verified = False
        self.assertEqual(self.cameras()[1]["code"], "no_person")

    def test_a_sealed_key_that_cannot_be_read_is_not_ready(self):
        self.person_signed_in()
        with db.session(self.engine, writing=True) as opened:
            opened.execute(select(Person)).scalars().one().immich_api_key_sealed = "not-a-sealed-key"
        status, body = self.cameras()
        self.assertEqual((status, body["ready"], body["code"]), (200, False, "no_key"))
        self.assertNotIn("not-a-sealed-key", str(body))


class OptedInTests(TransferCase):
    sign_in_env = {"OIDC_ISSUER": "https://id.example", "OIDC_CLIENT_ID": "darkroom", "OIDC_ALLOWED_EMAILS": EMAIL}
    token = "opted-in-session-token-canary-0123"

    def setUp(self):
        super().setUp()
        self.fake.state.admins = ("jo",)
        self.library()
        with db.session(self.engine, writing=True) as opened:
            person = opened.get(Person, add_person(opened, "jo"))
            person.email, person.immich_user_id = EMAIL, OWNER
            opened.add(User(sub="jo-sub", email=EMAIL, email_verified=True, last_seen=time.time()))
            opened.flush()
            opened.add(AuthSession(token_hash=oidc.hash_token(self.token), sub="jo-sub", created=time.time()))
            enrich_gate.opt_in(opened, self.settings, person, secretbox.seal(KEY, self.settings.secret_key), 1.0, "test")

    def get(self, path):
        status, _, data = fetch(self.base, "GET", path, {"Cookie": f"darkroom_session={self.token}"})
        self.replies.append(data)
        return status, data

    def test_an_opted_in_person_with_a_usable_key_gets_their_cameras_and_photos(self):
        status, data = self.get("/api/transfer/cameras")
        body = json.loads(data)
        self.assertEqual((status, body["ready"], body["code"]), (200, True, None))
        self.assertIn(("Example DemoPhone 1", 3), [(camera["label"], camera["count"]) for camera in body["cameras"]])
        camera = next(camera["id"] for camera in body["cameras"] if camera["label"] == "Example DemoPhone 1")
        self.assertEqual(self.get(f"/api/transfer/cameras/{camera}/photos")[0], 200)
        self.assertEqual(self.get(f"/api/transfer/photos/{asset_id(1)}/thumb")[0], 200)

    def test_an_opted_in_person_whose_key_ended_with_their_sign_in_is_told_to_add_a_key_and_immich_is_not_asked(self):
        with db.session(self.engine, writing=True) as opened:
            opened.get(User, "jo-sub").access_refused_at = 2.0
        before = len(self.fake.requests())
        status, data = self.get("/api/transfer/cameras")
        body = json.loads(data)
        self.assertEqual((status, body["ready"], body["code"], body["reason"]), (200, False, "no_key", transfer_library.NO_KEY))
        status, data = self.get(f"/api/transfer/photos/{asset_id(1)}/thumb")
        self.assertEqual((status, json.loads(data)), (409, {"error": transfer_library.NO_KEY}))
        self.assertEqual(len(self.fake.requests()), before)
        self.assertFalse(any(KEY.encode() in reply for reply in self.replies))


class NoImmichTests(ApiCase):
    def test_without_an_immich_address_the_page_says_so(self):
        patch = mock.patch.object(auth, "LOCAL_OWNER", Principal("session", EMAIL, EMAIL, "Jo", ()))
        patch.start()
        self.addCleanup(patch.stop)
        sealed = self.person("Jo", email=EMAIL)
        with db.session(self.engine, writing=True) as opened:
            person = opened.get(Person, sealed["id"])
            person.immich_user_id, person.immich_api_key_sealed = OWNER, secretbox.seal(KEY, self.settings.secret_key)
            opened.merge(User(sub=EMAIL, email=EMAIL, email_verified=True))
        status, body = self.call("GET", "/api/transfer/cameras")
        self.assertEqual((status, body["ready"], body["code"], body["reason"]), (200, False, "no_immich", transfer_library.NO_IMMICH))


class OutageTests(TransferCase):
    def signed(self):
        self.person_signed_in()
        self.library()

    def test_an_immich_that_is_down_is_a_clear_message_and_not_an_empty_list(self):
        self.signed()
        self.fake.mode("down")
        status, body = self.cameras()
        self.assertEqual(status, 503)
        self.assertIn("Immich", body["error"])
        self.assertNotIn(KEY, body["error"])
        self.assertEqual(self.call("GET", "/api/transfer/cameras/unknown/photos")[0], 503)
        self.assertEqual(self.call("GET", f"/api/transfer/photos/{asset_id(1)}/thumb")[0], 503)

    def test_an_immich_that_errors_is_a_503_and_one_that_refuses_the_key_is_a_502(self):
        self.signed()
        self.fake.mode("500")
        self.assertEqual(self.cameras()[0], 503)
        self.fake.mode("401")
        status, body = self.cameras()
        self.assertEqual(status, 502)
        self.assertNotIn(KEY, body["error"])

    def test_a_key_with_more_than_the_read_grants_is_refused_with_its_reason(self):
        self.signed()
        self.fake.state.key_permissions[KEY] = (*GRANTS, "asset.delete")
        status, body = self.cameras()
        self.assertEqual(status, 502)
        self.assertIn("permissions", body["error"])
        self.assertEqual([found for found in self.fake.requests() if found[0] == "POST"], [])


class PhotoGridTests(TransferCase):
    def setUp(self):
        super().setUp()
        self.person_signed_in()
        self.library()
        self.listed = {camera["label"]: camera["id"] for camera in self.cameras()[1]["cameras"]}

    def grid(self, label, query=""):
        return self.call("GET", f"/api/transfer/cameras/{self.listed[label]}/photos{query}")

    def test_the_grid_lists_the_cameras_photos_newest_first(self):
        status, body = self.grid("Example DemoPhone 1")
        self.assertEqual(status, 200)
        self.assertEqual([photo["id"] for photo in body["photos"]], [asset_id(3), asset_id(2), asset_id(1)])
        self.assertEqual(body["photos"][0], {"id": asset_id(3), "name": "IMG_4103.JPG", "taken": "2016-05-05T10:30:00Z"})
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["camera"]["label"], "Example DemoPhone 1")

    def test_the_unknown_camera_group_has_its_own_grid(self):
        body = self.grid("Unknown camera")[1]
        self.assertEqual([photo["id"] for photo in body["photos"]], [asset_id(6), asset_id(5)])
        self.assertEqual(self.call("GET", "/api/transfer/cameras/unknown/photos")[1]["total"], 2)

    def test_a_date_range_keeps_the_days_from_and_to_inclusive(self):
        found = self.grid("Example DemoPhone 1", "?from=2016-04-05&to=2016-05-05")[1]
        self.assertEqual([photo["id"] for photo in found["photos"]], [asset_id(3), asset_id(2)])
        self.assertEqual(self.grid("Example DemoPhone 1", "?from=2016-04-06&to=2016-05-04")[1]["photos"], [])
        self.assertEqual(self.grid("Example DemoPhone 1", "?to=2016-03-05")[1]["total"], 1)
        self.assertEqual(self.grid("Example DemoPhone 1", "?from=&to=")[1]["total"], 3)

    def test_a_bad_day_is_refused(self):
        for query in ("?from=yesterday", "?to=2016-13-01", "?from=20160305", "?to=2016-3-5"):
            with self.subTest(query=query):
                self.assertEqual(self.grid("Example DemoPhone 1", query)[0], 400)

    def test_a_camera_that_is_not_in_the_library_is_404_even_for_a_camera_only_someone_else_has(self):
        stranger = transfer_cameras.camera_id("Stranger", "Secret Cam")
        for wanted in ("nope", stranger, ""):
            with self.subTest(camera=wanted):
                status, body = self.call("GET", f"/api/transfer/cameras/{wanted or '%20'}/photos")
                self.assertEqual((status, body), (404, {"error": "no such camera"}))

    def test_the_grid_lists_recipients_for_the_picker(self):
        sam = self.person("Sam Example", email="sam@example.com", immich_user_id=OTHER, immich_api_key=OTHER_KEY)
        self.assertEqual(self.grid("Example DemoPhone 1")[1]["recipients"], [{"id": sam["id"], "name": "Sam Example"}])


class ThumbnailTests(TransferCase):
    def setUp(self):
        super().setUp()
        self.person_signed_in()
        self.library()

    def test_an_own_photo_comes_back_as_a_small_jpeg_through_the_session(self):
        status, headers, data = self.thumb(asset_id(1))
        self.assertEqual((status, headers["Content-Type"], headers["X-Content-Type-Options"]), (200, "image/jpeg", "nosniff"))
        self.assertNotIn(KEY, str(dict(headers)))
        shown = Image.open(io.BytesIO(data))
        self.assertEqual(shown.format, "JPEG")
        self.assertLessEqual(max(shown.size), 640)

    def test_an_id_that_is_not_in_the_owners_library_is_refused(self):
        for label, wanted in (("another person's photo", asset_id(9)), ("an id nobody has", asset_id(77)), ("a trashed photo", asset_id(8)),
                              ("a video", asset_id(7)), ("not an id", "not-an-id"), ("a path", "..%2F..%2Fapi%2Fusers%2Fme")):
            with self.subTest(label):
                status, _, data = self.thumb(wanted)
                self.assertEqual(status, 404, label)
                self.assertNotIn(b"JFIF", data)
        served = [path for method, path in self.fake.requests() if path.endswith("/original")]
        self.assertNotIn(f"/api/assets/{asset_id(9)}/original", served)

    def test_another_persons_photo_is_refused_even_when_immich_would_show_it_to_the_key(self):
        self.fake.state.shared.add(asset_id(9))
        self.assertEqual(self.thumb(asset_id(9))[0], 404)
        self.assertNotIn(f"/api/assets/{asset_id(9)}/original", [path for _, path in self.fake.requests()])

    def test_an_original_that_is_not_an_image_or_is_too_large_gets_a_placeholder(self):
        self.fake.add_asset(FakeAsset(asset_id(20), OWNER, b"not a picture at all", "IMG_4120.JPG", exif=exif("Example", "DemoPhone 1", "2016-03-05")))
        status, headers, data = self.thumb(asset_id(20))
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        self.assertEqual(Image.open(io.BytesIO(data)).size, transfer_library.thumbs.PLACEHOLDER_SIZE)
        with mock.patch.object(transfer_library, "MAX_ORIGINAL", 100):
            status, _, data = self.thumb(asset_id(1))
        self.assertEqual((status, Image.open(io.BytesIO(data)).size), (200, transfer_library.thumbs.PLACEHOLDER_SIZE))

    def test_a_photo_that_vanishes_from_immich_between_the_list_and_the_picture_is_404(self):
        self.fake.state.missing_status = 404
        self.assertEqual(self.thumb(asset_id(77))[0], 404)

    def test_an_original_whose_bytes_do_not_match_immichs_checksum_is_a_502(self):
        self.fake.state.assets[0].checksum = "AAAAAAAAAAAAAAAAAAAAAAAAAAA="
        status, _, data = self.thumb(asset_id(1))
        self.assertEqual(status, 502)
        self.assertNotIn(b"JFIF", data)


class RouteTests(unittest.TestCase):
    def test_every_transfer_route_is_a_session_route(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES if "/transfer/" in route.path and "/transfer/transfers" not in route.path}
        self.assertEqual(found, {"GET /api/transfer/cameras": "session", "GET /api/transfer/cameras/{camera}/photos": "session",
                                 "POST /api/transfer/cameras/{camera}/hide": "session", "POST /api/transfer/cameras/{camera}/show": "session",
                                 "POST /api/transfer/cameras/{camera}/move": "session", "GET /api/transfer/moves/{move}": "session", "GET /api/transfer/moves": "session",
                                 "GET /api/transfer/photos/{asset}/thumb": "session"})

    def test_the_immich_allowlist_gained_no_write_route(self):
        for method, path in (("DELETE", "/api/assets"), ("PUT", "/api/assets/x"), ("POST", "/api/assets"), ("GET", "/api/assets/a/thumbnail")):
            with self.subTest(route=(method, path)), self.assertRaises(immich.ImmichFailed):
                immich.require_allowed_request(method, path)


class GroupingTests(unittest.TestCase):
    def shot(self, number, make, model, day, zone=None, clock="23:59:59"):
        asset = immich.Asset(asset_id(number), OWNER, None, f"{number:040x}", f"IMG_{number}.JPG", "IMAGE", "timeline", None, False, False)
        return immich.Nearby(asset, datetime.fromisoformat(f"{day}T{clock}+00:00").astimezone(UTC), make, model, None, None, None, zone)

    def test_the_local_day_comes_from_the_zone_and_falls_back_to_utc_when_there_is_none(self):
        cases = (
            ("west of UTC, late evening there is the next day in UTC", "2016-03-06", "07:30:00", "UTC-8", "2016-03-05", True),
            ("east of UTC, early morning there is the day after", "2016-03-05", "20:30:00", "UTC+5:30", "2016-03-06", True),
            ("east of UTC just after local midnight", "2016-03-05", "15:30:00", "UTC+09:00", "2016-03-06", True),
            ("west of UTC just after local midnight", "2016-03-06", "08:30:00", "UTC-0800", "2016-03-06", True),
            ("plain UTC", "2016-03-05", "23:30:00", "UTC", "2016-03-05", True),
            ("no zone: the UTC day, said to be approximate", "2016-03-05", "23:30:00", None, "2016-03-05", False),
            ("a zone nobody knows", "2016-03-05", "23:30:00", "Nowhere/Land", "2016-03-05", False),
            ("an offset out of range", "2016-03-05", "23:30:00", "UTC+15", "2016-03-05", False),
            ("minutes out of range", "2016-03-05", "23:30:00", "UTC+5:75", "2016-03-05", False),
            ("a name that is not a zone", "2016-03-05", "23:30:00", "../etc/passwd", "2016-03-05", False),
            ("a named zone before the spring change", "2016-03-13", "09:30:00", "America/Los_Angeles", "2016-03-13", True),
            ("a named zone just before midnight after the change", "2016-03-14", "06:59:00", "America/Los_Angeles", "2016-03-13", True),
            ("a named zone just after midnight after the change", "2016-03-14", "07:30:00", "America/Los_Angeles", "2016-03-14", True),
            ("the same instant in a fixed winter offset is still the day before", "2016-03-14", "07:30:00", "UTC-8", "2016-03-13", True),
            ("the earliest instant west of UTC overflows: the UTC day, approximate", "0001-01-01", "00:00:00", "UTC-8", "0001-01-01", False),
            ("the latest instant east of UTC overflows: the UTC day, approximate", "9999-12-31", "23:30:00", "UTC+1", "9999-12-31", False),
            ("the earliest instant in a named zone west of UTC overflows", "0001-01-01", "00:00:00", "America/Los_Angeles", "0001-01-01", False),
            ("a named zone in the autumn change", "2016-11-06", "07:30:00", "America/Los_Angeles", "2016-11-06", True),
        )
        for label, day, clock, zone, expected, exact in cases:
            with self.subTest(label):
                found = transfer_cameras.local_day(self.shot(1, "A", "B", day, zone, clock))
                self.assertEqual((found[0].isoformat(), found[1]), (expected, exact))

    def test_a_range_is_whole_utc_days_inclusive_at_both_ends(self):
        late = self.shot(1, "A", "B", "2016-03-05")
        camera = transfer_cameras.cameras_from([late])[0]
        for since, until, expected in ((date(2016, 3, 5), date(2016, 3, 5), 1), (date(2016, 3, 6), None, 0), (None, date(2016, 3, 4), 0), (None, None, 1)):
            with self.subTest(since=since, until=until):
                self.assertEqual(len(transfer_cameras.chosen_from([late], camera, since, until)), expected)

    def test_a_late_evening_photo_belongs_to_its_own_day_for_the_range(self):
        shots = [self.shot(1, "A", "B", "2016-03-05")]
        camera = transfer_cameras.cameras_from(shots)[0]
        self.assertEqual(len(transfer_cameras.chosen_from(shots, camera, date(2016, 3, 5), date(2016, 3, 5))), 1)
        self.assertEqual(transfer_cameras.chosen_from(shots, camera, date(2016, 3, 6), None), [])

    def test_a_non_utc_evening_photo_is_in_its_own_days_range_and_not_the_next(self):
        evening = self.shot(1, "A", "B", "2016-03-05", "UTC-5", "01:30:00")
        camera = transfer_cameras.cameras_from([evening])[0]
        self.assertEqual([shot.asset.id for shot in transfer_cameras.chosen_from([evening], camera, None, date(2016, 3, 4))], [asset_id(1)])
        self.assertEqual(transfer_cameras.chosen_from([evening], camera, date(2016, 3, 5), None), [])
        self.assertEqual(transfer_cameras.local_day(evening)[0].isoformat(), "2016-03-04")

    def test_both_date_inputs_on_the_same_day_select_that_local_day_not_the_utc_day(self):
        late = self.shot(1, "A", "B", "2016-03-06", "UTC-8", "07:30:00")
        early = self.shot(2, "A", "B", "2016-03-05", "UTC+5:30", "20:30:00")
        unzoned = self.shot(3, "A", "B", "2016-03-05", None, "23:30:00")
        shots = [late, early, unzoned]
        camera = transfer_cameras.cameras_from(shots)[0]
        for day, expected in (("2016-03-05", [asset_id(1), asset_id(3)]), ("2016-03-06", [asset_id(2)]), ("2016-03-07", [])):
            with self.subTest(day=day):
                found = transfer_cameras.chosen_from(shots, camera, date.fromisoformat(day), date.fromisoformat(day))
                self.assertEqual(sorted(shot.asset.id for shot in found), expected)

    def test_sorting_stays_on_the_utc_instant_while_days_are_local(self):
        west = self.shot(1, "A", "B", "2016-03-06", "UTC-8", "07:30:00")
        east = self.shot(2, "A", "B", "2016-03-06", "UTC+9", "01:00:00")
        camera = transfer_cameras.cameras_from([east, west])[0]
        self.assertEqual([shot.asset.id for shot in transfer_cameras.chosen_from([east, west], camera, None, None)], [asset_id(1), asset_id(2)])

    def test_the_preview_is_newest_first_and_counts_every_matching_photo(self):
        west = self.shot(1, "A", "B", "2016-03-06", "UTC-8", "07:30:00")
        east = self.shot(2, "A", "B", "2016-03-06", "UTC+9", "01:00:00")
        camera = transfer_cameras.cameras_from([east, west])[0]
        found = transfer_cameras.preview_from([east, west], camera, None, None)
        self.assertEqual(([photo.id for photo in found.photos], found.total), ([asset_id(1), asset_id(2)], 2))
        self.assertEqual([photo.taken for photo in found.photos], ["2016-03-06T07:30:00Z", "2016-03-06T01:00:00Z"])

    def test_a_preview_of_more_than_twenty_four_shows_twenty_four_distinct_photos_and_the_full_total(self):
        shots = [self.shot(number, "A", "B", "2016-03-05") for number in range(1, 131)]
        camera = transfer_cameras.cameras_from(shots)[0]
        found = transfer_cameras.preview_from(shots, camera, None, None)
        self.assertEqual((len(found.photos), len({photo.id for photo in found.photos}), found.total), (24, 24, 130))

    def test_a_cameras_span_is_in_local_days_and_is_approximate_only_when_a_photo_has_no_zone(self):
        zoned = [self.shot(1, "A", "B", "2016-03-06", "UTC-8", "07:30:00"), self.shot(2, "A", "B", "2016-03-05", "UTC+5:30", "20:30:00")]
        (camera,) = transfer_cameras.cameras_from(zoned)
        self.assertEqual((camera.first, camera.last, camera.approximate), ("2016-03-05", "2016-03-06", False))
        (mixed,) = transfer_cameras.cameras_from([*zoned, self.shot(3, "A", "B", "2016-03-04", None, "23:30:00")])
        self.assertEqual((mixed.first, mixed.last, mixed.approximate), ("2016-03-04", "2016-03-06", True))

    def test_ties_in_the_count_are_ordered_by_label(self):
        shots = [self.shot(1, "B", "Two", "2016-03-05"), self.shot(2, "A", "One", "2016-03-05")]
        self.assertEqual([camera.label for camera in transfer_cameras.cameras_from(shots)], ["A One", "B Two"])


class LibraryFilterTests(TransferCase):
    def setUp(self):
        super().setUp()
        self.person_signed_in()

    def tricky(self):
        self.add(1)
        self.add(2, owner=OTHER, name=SECRET_NAME, make="Stranger", model="Secret Cam")
        self.add(3, library_id="lib-external", name="IMG_4103-external.JPG", make="Stranger", model="External Cam")
        self.add(4, offline=True, name="IMG_4104-offline.JPG", make="Stranger", model="Offline Cam")
        self.fake.state.shared.add(asset_id(2))
        self.fake.state.search_shared = True

    def assert_only_the_first(self):
        listed = self.cameras()[1]
        self.assertEqual([(camera["label"], camera["count"]) for camera in listed["cameras"]], [("Example DemoPhone 1", 1)])
        for text in ("Secret Cam", "External Cam", "Offline Cam", SECRET_NAME):
            self.assertNotIn(text, str(listed))
        for hidden in (2, 3, 4):
            self.assertEqual(self.thumb(asset_id(hidden))[0], 404, hidden)
        self.assertEqual(self.thumb(asset_id(1))[0], 200)
        known = {transfer_cameras.camera_id(make, model) for make, model in (("Stranger", "Secret Cam"), ("Stranger", "External Cam"), ("Stranger", "Offline Cam"))}
        for camera in known:
            self.assertEqual(self.call("GET", f"/api/transfer/cameras/{camera}/photos")[0], 404)

    def test_another_owners_external_library_and_offline_assets_that_the_search_returns_are_not_listed_counted_or_thumbnailed(self):
        self.tricky()
        self.assertIn(asset_id(2), str(self.fake.state.shared))
        self.assert_only_the_first()

    def test_the_same_holds_for_an_administrators_key(self):
        self.tricky()
        self.fake.state.admins = ("jo",)
        self.fake.state.key_permissions[KEY] = ("all",)
        self.assert_only_the_first()

    def test_a_partners_photos_of_the_same_camera_are_not_counted_in_the_list_or_the_grid(self):
        self.add(1)
        self.add(2)
        self.add(3, owner=OTHER)
        self.add(4, owner=OTHER)
        self.fake.state.shared.update({asset_id(3), asset_id(4)})
        self.fake.state.search_shared = True
        listed = self.cameras()[1]["cameras"]
        self.assertEqual([(found["label"], found["count"]) for found in listed], [("Example DemoPhone 1", 2)])
        body = self.call("GET", f"/api/transfer/cameras/{listed[0]['id']}/photos")[1]
        self.assertEqual((body["total"], sorted(photo["id"] for photo in body["photos"])), (2, [asset_id(1), asset_id(2)]))

    def test_a_trashed_asset_in_the_search_answer_is_not_listed_or_thumbnailed(self):
        self.add(1)
        self.add(5, make="Stranger", model="Trash Cam", trashed=True)
        listed = self.cameras()[1]
        self.assertEqual([(camera["label"], camera["count"]) for camera in listed["cameras"]], [("Example DemoPhone 1", 1)])
        self.assertEqual(self.thumb(asset_id(5))[0], 404)

    def test_the_grid_shows_at_most_twenty_four_random_photos_and_says_how_many_there_are(self):
        for number in range(1, 121):
            self.add(number)
        camera = self.cameras()[1]["cameras"][0]["id"]
        body = self.call("GET", f"/api/transfer/cameras/{camera}/photos")[1]
        self.assertEqual((len(body["photos"]), len({photo["id"] for photo in body["photos"]}), body["total"]), (24, 24, 120))
        again = self.call("GET", f"/api/transfer/cameras/{camera}/photos")[1]
        self.assertEqual(again["total"], 120)

    def test_a_key_without_the_counting_permission_is_told_so_and_nothing_is_listed(self):
        self.add(1)
        self.fake.state.key_permissions[KEY] = ("asset.download", "asset.read", "server.about", "user.read")
        status, body = self.cameras()
        self.assertEqual(status, 502)
        self.assertIn("Asset statistics", body["error"])


class LocalDayThroughImmichTests(TransferCase):
    def setUp(self):
        super().setUp()
        self.person_signed_in()

    def zoned(self, number, taken, zone, **extra):
        found = {**exif("Example", "DemoPhone 1", "2016-03-06"), "dateTimeOriginal": taken}
        if zone:
            found["timeZone"] = zone
        return self.fake.add_asset(FakeAsset(asset_id(number), OWNER, jpeg(), f"IMG_{4100 + number}.JPG", exif=found, **extra))

    def test_a_late_evening_photo_west_of_utc_is_on_its_local_day_in_the_summary_and_the_filter(self):
        self.zoned(1, "2016-03-06T07:30:00.000Z", "UTC-8")
        camera = self.cameras()[1]["cameras"][0]
        self.assertEqual((camera["first"], camera["last"], camera["approximate"]), ("2016-03-05", "2016-03-05", False))
        grid = f"/api/transfer/cameras/{camera['id']}/photos"
        self.assertEqual(self.call("GET", f"{grid}?from=2016-03-05&to=2016-03-05")[1]["total"], 1)
        self.assertEqual(self.call("GET", f"{grid}?from=2016-03-06&to=2016-03-06")[1]["total"], 0)
        body = self.call("GET", grid)[1]
        self.assertEqual((body["camera"]["first"], body["camera"]["approximate"], body["photos"][0]["taken"]), ("2016-03-05", False, "2016-03-06T07:30:00Z"))

    def test_one_photo_with_an_extreme_capture_time_does_not_break_the_list_or_the_grid(self):
        self.zoned(1, "2016-03-06T07:30:00.000Z", "UTC-8")
        self.zoned(2, "0001-01-01T00:00:00.000Z", "UTC-8")
        self.zoned(3, "9999-12-31T23:30:00.000Z", "UTC+1")
        status, body = self.cameras()
        self.assertEqual(status, 200)
        (camera,) = body["cameras"]
        self.assertEqual((camera["count"], camera["first"], camera["last"], camera["approximate"]), (3, "0001-01-01", "9999-12-31", True))
        status, grid = self.call("GET", f"/api/transfer/cameras/{camera['id']}/photos?from=2016-03-05&to=2016-03-05")
        self.assertEqual((status, [photo["id"] for photo in grid["photos"]]), (200, [asset_id(1)]))
        self.assertEqual(self.call("GET", f"/api/transfer/cameras/{camera['id']}/photos")[1]["total"], 3)

    def test_a_photo_with_no_zone_uses_its_utc_day_and_says_so(self):
        self.zoned(1, "2016-03-06T07:30:00.000Z", None)
        camera = self.cameras()[1]["cameras"][0]
        self.assertEqual((camera["first"], camera["approximate"]), ("2016-03-06", True))
        self.assertEqual(self.call("GET", f"/api/transfer/cameras/{camera['id']}/photos")[1]["camera"]["approximate"], True)

    def test_a_photo_with_only_a_file_time_has_no_local_day_even_when_a_zone_is_listed(self):
        self.fake.add_asset(FakeAsset(asset_id(2), OWNER, jpeg(), "IMG_4102.JPG", exif={"make": "Example", "model": "DemoPhone 1", "timeZone": "UTC-8"},
                                      file_created_at="2016-03-06T07:30:00.000Z"))
        camera = self.cameras()[1]["cameras"][0]
        self.assertEqual((camera["first"], camera["approximate"]), ("2016-03-06", True))


class DemoLibraryTests(unittest.TestCase):
    def test_the_demo_library_has_made_up_cameras_an_unknown_group_and_a_picture_for_each_photo(self):
        shots = demo.transfer_shots()
        cameras = transfer_cameras.cameras_from(shots)
        self.assertEqual([(camera.label, camera.count) for camera in cameras],
                         [("Example ProCam 7", 120), ("Example DemoPhone 1", 24), ("Example DemoPhone 2", 12), ("Example Compact C3", 9), ("Unknown camera", 6)])
        self.assertEqual(shots[0].asset.file_name, "IMG_4101.JPG")
        source = demo.TransferSource()
        self.assertEqual(Image.open(io.BytesIO(source.thumbnail(shots[0].asset.id).data)).format, "JPEG")
        with self.assertRaises(LookupError):
            source.thumbnail(asset_id(1))

    def test_a_demo_server_serves_the_demo_library_without_immich(self):
        settings = settings_from(DARKROOM_DEMO="1")
        self.assertTrue(config.demo_allowed(settings))
        person = Person(name="Avery Example", slug="avery", immich_user_id=demo.IMMICH_USERS["avery"], immich_api_key_sealed=demo.DEMO_SEALED_KEY,
                        originals_path="a", google_only_path="b", created=1.0)
        source = transfer_library.open_source(settings, person)
        self.assertIsInstance(source, demo.TransferSource)
        self.assertEqual(sum(camera.count for camera in source.cameras()), 171)
        person.immich_api_key_sealed = None
        with self.assertRaises(transfer_library.NotReady):
            transfer_library.open_source(settings, person)


if __name__ == "__main__":
    unittest.main()
