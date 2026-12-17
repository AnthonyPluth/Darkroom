import hashlib
import unittest
from datetime import UTC, datetime
from unittest import mock

from darkroom import tls
from darkroom.providers import immich
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
from tests.privacy import no_leaks

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
ASSET = "33333333-3333-4333-8333-333333333333"
PERSON_KEY = "enrich-place-time-person-key"
ADMIN_KEY = "enrich-place-time-admin-key"
DATA = b"generated place and time original bytes"
SHA1 = hashlib.sha1(DATA, usedforsecurity=False).hexdigest()
TAKEN = "2019-07-04T12:30:15+02:00"
PLACE = {"latitude": 12.3456789, "longitude": 98.7654321}
EMPTY = {"dateTimeOriginal": None, "timeZone": None, "latitude": None, "longitude": None, "description": None}


def utc_text(value):
    return datetime.fromisoformat(value).astimezone(UTC).isoformat().replace("+00:00", "Z")


class PlaceAndTimeTests(unittest.TestCase):
    def setUp(self):
        self.person = FakePerson("jo", OWNER, "lib-jo", PERSON_KEY)
        self.fake = FakeImmich([self.person], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.permissions = ("all",)
        self.asset = self.fake.add_asset(FakeAsset(ASSET, OWNER, DATA, exif=dict(EMPTY), file_created_at="2026-01-01T00:00:00.000Z"))
        self.client = immich.Client(self.fake.url, ADMIN_KEY, timeout=3)
        self.reader = immich.EnrichReader(self.client, PERSON_KEY, OWNER)
        self.sent = []

    def fill(self, body, asset_id=ASSET):
        self.reader.fill(asset_id, body, lambda: self.sent.append(dict(body)))

    def puts(self):
        return [path for method, path in self.fake.requests() if method == "PUT"]

    def created_at(self, value):
        real = immich.Client.call

        def answer(client, method, path, *args, **kwargs):
            found = real(client, method, path, *args, **kwargs)
            if method == "GET" and path == f"/api/assets/{ASSET}" and isinstance(found, dict):
                found["fileCreatedAt"] = value
            return found
        return mock.patch.object(immich.Client, "call", answer)

    def refused(self, body, pattern="."):
        self.fake.state.requests.clear()
        before = dict(self.asset.exif)
        with self.assertRaisesRegex(immich.NotMissing, pattern):
            self.fill(body)
        self.assertEqual((self.puts(), self.asset.exif), ([], before))

    def test_a_missing_place_is_filled_with_one_put_that_carries_both_axes_and_nothing_else(self):
        self.fill(dict(PLACE))
        self.assertEqual(self.fake.updates(), [(ASSET, PLACE)])
        self.assertEqual(self.puts(), [f"/api/assets/{ASSET}"])
        self.assertEqual((self.asset.exif["latitude"], self.asset.exif["longitude"]), (PLACE["latitude"], PLACE["longitude"]))
        self.assertEqual({k: v for k, v in self.asset.exif.items() if k not in PLACE}, {k: v for k, v in EMPTY.items() if k not in PLACE})
        self.assertEqual(self.asset.data, DATA)

    def test_the_place_0_0_counts_as_missing(self):
        self.asset.exif.update(latitude=0, longitude=0.0)
        self.fill(dict(PLACE))
        self.assertEqual(self.fake.updates(), [(ASSET, PLACE)])

    def test_a_present_place_is_never_overwritten(self):
        for present in ((1.5, 2.5), (PLACE["latitude"], PLACE["longitude"]), (0, 2.5), (1.5, 0), (None, 2.5), (1.5, None), ("0", "0"),
                        (False, False), (0, None)):
            self.asset.exif.update(latitude=present[0], longitude=present[1])
            with self.subTest(present=present):
                self.refused(dict(PLACE))
        self.assertEqual((self.fake.updates(), self.sent), ([], []))

    def test_an_answer_that_leaves_out_an_axis_is_never_filled(self):
        for field in ("latitude", "longitude"):
            self.asset.exif = {**EMPTY}
            del self.asset.exif[field]
            with self.subTest(field=field):
                self.refused(dict(PLACE), "whether the asset has a place")
        self.assertEqual(self.fake.updates(), [])

    def test_a_time_immich_has_no_value_for_is_filled_with_its_offset(self):
        self.fill({"dateTimeOriginal": TAKEN})
        self.assertEqual(self.fake.updates(), [(ASSET, {"dateTimeOriginal": TAKEN})])
        self.assertEqual((self.asset.exif["dateTimeOriginal"], self.asset.exif["timeZone"]), (utc_text(TAKEN), "UTC+02:00"))

    def test_immichs_file_time_fallback_counts_as_missing(self):
        self.asset.exif["dateTimeOriginal"] = "2026-01-01T00:00:00.000Z"
        for created in ("2026-01-01T00:00:00.000Z", "2026-01-01T00:00:01.000Z", "2025-12-31T23:59:59.000Z"):
            self.asset.exif.update(dateTimeOriginal="2026-01-01T00:00:00.000Z", timeZone=None)
            self.fake.state.updates.clear()
            with self.subTest(created=created), self.created_at(created):
                self.fill({"dateTimeOriginal": TAKEN})
                self.assertEqual(self.fake.updates(), [(ASSET, {"dateTimeOriginal": TAKEN})])

    def test_a_wall_clock_with_no_offset_gets_only_its_offset(self):
        for taken in ("2019-07-04T12:30:15+02:00", "2019-07-04T12:30:15-12:00", "2019-07-04T12:30:15+14:00", "2019-07-04T12:30:15-00:30",
                      "2019-07-04T12:30:15+05:45", "2019-07-04T12:30:15+00:00"):
            self.asset.exif.update(dateTimeOriginal="2019-07-04T12:30:15.000Z", timeZone=None)
            self.fake.state.updates.clear()
            with self.subTest(taken=taken), self.created_at("2026-01-01T00:00:00.000Z"):
                self.fill({"dateTimeOriginal": taken})
                self.assertEqual(self.fake.updates(), [(ASSET, {"dateTimeOriginal": taken})])
                self.assertEqual(self.asset.exif["dateTimeOriginal"], utc_text(taken))

    def test_a_time_someone_may_have_entered_is_left_as_it_is(self):
        self.asset.exif.update(dateTimeOriginal="2019-07-04T09:00:00.000Z", timeZone=None)
        for created in ("2026-01-01T00:00:00.000Z", "2019-07-04T09:00:01.500Z", None, "not a time", "2019-07-04T09:00:00"):
            with self.subTest(created=created), self.created_at(created):
                self.refused({"dateTimeOriginal": TAKEN}, "may have been entered")
        with self.created_at("2026-01-01T00:00:00.000Z"):
            self.refused({"dateTimeOriginal": "2019-07-04T12:30:16+02:00"}, "may have been entered")
            self.asset.exif["dateTimeOriginal"] = "2019-07-04T12:30:15.250Z"
            self.refused({"dateTimeOriginal": "2019-07-04T12:30:15+02:00"}, "may have been entered")
        self.assertEqual(self.fake.updates(), [])

    def test_a_time_with_its_offset_is_never_overwritten(self):
        for zone in ("UTC+02:00", "UTC", "Europe/Paris", "", 0):
            self.asset.exif.update(dateTimeOriginal="2019-07-04T10:30:15.000Z", timeZone=zone)
            with self.subTest(zone=zone):
                self.refused({"dateTimeOriginal": TAKEN}, "already has a capture time")
        self.assertEqual(self.fake.updates(), [])

    def test_an_unreadable_time_or_an_answer_that_leaves_one_out_is_never_filled(self):
        for shown in ("yesterday", "2019-07-04T12:30:15", 5, True):
            self.asset.exif.update(dateTimeOriginal=shown, timeZone=None)
            with self.subTest(shown=shown):
                self.refused({"dateTimeOriginal": TAKEN})
        for field in ("dateTimeOriginal", "timeZone"):
            self.asset.exif = {**EMPTY}
            del self.asset.exif[field]
            with self.subTest(field=field):
                self.refused({"dateTimeOriginal": TAKEN}, "whether the asset has a capture time")
        self.assertEqual(self.fake.updates(), [])

    def test_every_field_sent_must_be_missing_or_nothing_is_sent(self):
        self.asset.exif["description"] = "the person typed this"
        self.refused({"description": "generated description text", **PLACE}, "already has a description")
        self.asset.exif.update(description=None, latitude=1.0, longitude=2.0)
        self.refused({"dateTimeOriginal": TAKEN, **PLACE}, "already has a place")
        self.asset.exif.update(latitude=None, longitude=None, timeZone="UTC+02:00", dateTimeOriginal="2019-07-04T10:30:15.000Z")
        self.refused({"dateTimeOriginal": TAKEN, **PLACE}, "already has a capture time")
        self.assertEqual((self.fake.updates(), self.sent), ([], []))

    def test_a_place_and_a_time_both_missing_go_in_one_put(self):
        self.fill({"dateTimeOriginal": TAKEN, **PLACE})
        self.assertEqual(self.fake.updates(), [(ASSET, {**PLACE, "dateTimeOriginal": TAKEN})])
        self.assertEqual(len(self.puts()), 1)

    def test_a_body_with_anything_unchecked_is_refused_before_any_request(self):
        bodies = (
            {}, None, [], "x", {"rating": 5}, {"isFavorite": True}, {"visibility": "locked"}, {"livePhotoVideoId": OTHER},
            {"timeZone": "UTC+02:00"}, {"Description": "generated text"}, {"dateTimeOriginal": TAKEN, "timeZone": "UTC+02:00"},
            {"latitude": 1.0}, {"longitude": 1.0}, {"latitude": None, "longitude": None}, {"latitude": 0, "longitude": 0},
            {"latitude": 0.0, "longitude": -0.0}, {"latitude": 91, "longitude": 1}, {"latitude": 1, "longitude": -180.5},
            {"latitude": float("nan"), "longitude": 1}, {"latitude": 1, "longitude": float("inf")}, {"latitude": True, "longitude": 1},
            {"latitude": "1.0", "longitude": "2.0"}, {"dateTimeOriginal": None}, {"dateTimeOriginal": ""},
            {"dateTimeOriginal": "2019-07-04T12:30:15"}, {"dateTimeOriginal": "2019-07-04T12:30:15Z"},
            {"dateTimeOriginal": "2019-07-04T12:30:15.000+02:00"}, {"dateTimeOriginal": "2019-07-04 12:30:15+02:00"},
            {"dateTimeOriginal": "2019-07-04T12:30:15+0200"}, {"dateTimeOriginal": "2019-07-04T12:30:15+15:00"},
            {"dateTimeOriginal": "2019-07-04T12:30:15-12:30"}, {"dateTimeOriginal": "2019-07-04T12:30:15+02:60"},
            {"dateTimeOriginal": "2019-13-04T12:30:15+02:00"}, {"dateTimeOriginal": "2019-07-04T25:30:15+02:00"},
            {"dateTimeOriginal": 1562236215}, {"dateTimeOriginal": TAKEN + "\n"}, {"description": None, **PLACE},
            {"description": " ", "dateTimeOriginal": TAKEN},
        )
        with mock.patch.object(tls, "urlopen") as opened:
            for body in bodies:
                with self.subTest(body=body), self.assertRaises(immich.ImmichFailed) as caught:
                    self.reader.fill(ASSET, body, lambda: self.sent.append("sent"))
                self.assertNotIsInstance(caught.exception, immich.NotMissing)
                with self.subTest(client=body), self.assertRaises(immich.ImmichFailed):
                    self.client.update_asset(PERSON_KEY, ASSET, body)
        opened.assert_not_called()
        self.assertEqual((self.fake.requests(), self.sent), ([], []))

    def test_the_body_sent_is_rebuilt_from_the_checked_values(self):
        body = {"latitude": 1, "longitude": -2, "dateTimeOriginal": TAKEN}
        self.fill(body)
        self.assertEqual(self.fake.updates(), [(ASSET, {"latitude": 1.0, "longitude": -2.0, "dateTimeOriginal": TAKEN})])
        self.assertEqual(body, {"latitude": 1, "longitude": -2, "dateTimeOriginal": TAKEN})

    def test_a_place_whose_answer_was_lost_is_not_sent_again(self):
        self.fake.state.lose_updates = 1
        with self.assertRaises(immich.ImmichFailed):
            self.fill(dict(PLACE))
        self.refused(dict(PLACE), "already has a place")
        self.assertEqual(self.fake.updates(), [(ASSET, PLACE)])

    def test_a_time_whose_answer_was_lost_is_not_sent_again(self):
        self.fake.state.lose_updates = 1
        with self.assertRaises(immich.ImmichFailed):
            self.fill({"dateTimeOriginal": TAKEN})
        self.refused({"dateTimeOriginal": TAKEN}, "already has a capture time")
        self.assertEqual(len(self.fake.updates()), 1)

    def test_custody_and_the_key_are_checked_before_a_place_or_a_time_is_sent(self):
        live = self.fake.add_asset(FakeAsset("44444444-4444-4444-8444-444444444444", OWNER, DATA + b"live", exif=dict(EMPTY), live_video_id=OTHER))
        foreign = self.fake.add_asset(FakeAsset("55555555-5555-4555-8555-555555555555", OTHER, DATA + b"other", exif=dict(EMPTY)))
        trashed = self.fake.add_asset(FakeAsset("66666666-6666-4666-8666-666666666666", OWNER, DATA + b"trash", exif=dict(EMPTY), trashed=True))
        for asset in (live, foreign, trashed):
            for body in (dict(PLACE), {"dateTimeOriginal": TAKEN}):
                with self.subTest(asset=asset.id, body=body), self.assertRaises(immich.ImmichFailed):
                    self.fill(body, asset_id=asset.id)
        self.fake.state.permissions = ("user.read", "server.about", "asset.read", "asset.download")
        with self.assertRaisesRegex(immich.ImmichFailed, "exactly the all"):
            self.fill(dict(PLACE))
        self.assertEqual((self.fake.updates(), self.puts(), self.sent), ([], [], []))

    def test_nothing_private_escapes_a_refusal(self):
        replies = []
        canary_time = "2019-07-04T12:30:15+02:00"
        with no_leaks(self, PERSON_KEY, ADMIN_KEY, canary_time, "12.3456789", replies=replies):
            replies.extend([repr(self.reader).encode(), repr(self.client).encode()])
            for body in ({"latitude": 12.3456789}, {"dateTimeOriginal": canary_time[:-6]}, {"dateTimeOriginal": canary_time, "rating": 5}):
                with self.assertRaises(immich.ImmichFailed) as caught:
                    self.fill(body)
                replies.append(str(caught.exception).encode())
            self.asset.exif.update(latitude=12.3456789, longitude=2.0, timeZone="UTC+02:00", dateTimeOriginal="2019-07-04T10:30:15.000Z")
            for body in (dict(PLACE), {"dateTimeOriginal": canary_time}):
                with self.assertRaises(immich.NotMissing) as caught:
                    self.fill(body)
                replies.append(str(caught.exception).encode())


if __name__ == "__main__":
    unittest.main()
