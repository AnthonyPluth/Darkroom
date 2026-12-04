import dataclasses
import hashlib
import io
import json
import re
import unittest
from datetime import UTC, datetime
from unittest import mock

from PIL import ExifTags, Image
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from darkroom.domain import managed_compound, managed_manifest, managed_metadata, managed_upload, xmp
from darkroom.domain.managed_metadata import Resource, complete_live_photo, complete_receipt, intend, snapshot
from darkroom.providers import immich
from darkroom.storage.models import Export, GoogleAccount, ManagedCompound, ManagedCompoundMember, ManagedImportIntent, ManagedImportReceipt, Person
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson, extract
from tests.privacy import no_leaks
from tests.shared import shared_database

OWNER = "11111111-1111-4111-8111-111111111111"
EXISTING = "33333333-3333-4333-8333-333333333333"
PERSON_KEY = "metadata-person-key-canary"
ADMIN_KEY = "metadata-admin-key-canary"
FILENAME = "generated-metadata-name-canary.jpg"
VIDEO_NAME = "generated-live-video-canary.mov"
RAW_NAME = "generated-raw-name-canary.dng"
GRANTS = ("asset.download", "asset.read", "asset.upload", "server.about", "user.read")
NOW = 1_800_000_000.0
ROME, ACCRA = (45.4340, 12.3388), (5.6037, -0.1870)
SUMMER = 1562243415.0
DESCRIBED = 'A made-up <square> & "quay"'
ALLOWED = re.compile(r"GET /api/(users/me|server/about|api-keys/me|assets/[0-9a-f-]{36}(/original)?)|POST /api/(assets|assets/bulk-upload-check|search/metadata)")


def sha1(data):
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def photo(seed, taken=None, offset=None, place=None, description=None):
    exif, tags = Image.Exif(), {}
    if description is not None:
        exif[ExifTags.Base.ImageDescription] = tags["IFD0:ImageDescription"] = description
    if taken is not None:
        exif.get_ifd(ExifTags.IFD.Exif)[ExifTags.Base.DateTimeOriginal] = tags["ExifIFD:DateTimeOriginal"] = taken
    if offset is not None:
        exif.get_ifd(ExifTags.IFD.Exif)[ExifTags.Base.OffsetTimeOriginal] = tags["ExifIFD:OffsetTimeOriginal"] = offset
    if place is not None:
        def dms(value):
            return float(int(abs(value))), float(int(abs(value) * 60) % 60), round(abs(value) * 3600 % 60, 4)
        exif.get_ifd(ExifTags.IFD.GPSInfo).update({1: "N" if place[0] >= 0 else "S", 2: dms(place[0]), 3: "E" if place[1] >= 0 else "W", 4: dms(place[1])})
        tags["Composite:GPSLatitude"], tags["Composite:GPSLongitude"] = place
    out = io.BytesIO()
    Image.new("RGB", (8, 8), tuple(hashlib.sha1(seed.encode()).digest()[:3])).save(out, "JPEG", exif=exif.tobytes())
    return out.getvalue(), tags


def seed_rows(engine):
    with engine.begin() as connection:
        connection.execute(insert(Person).values(id=1, name="Jo", slug="jo", originals_path="o", google_only_path="g", created=1.0))
        connection.execute(insert(GoogleAccount).values(id=1, email="jo@example.test", default_person_id=1, created=1.0))
        connection.execute(insert(Export).values(id=1, account_id=1, kind="manual"))
        connection.execute(insert(ManagedImportIntent).values(id=1, person_id=1, export_id=1, owner_id=OWNER, resource_manifest="{}", created_at=1.0))


class ManagedMetadataTests(unittest.TestCase):
    def setUp(self):
        self.engine = shared_database(self, "managed-metadata", seed_rows, migrate=True)
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", PERSON_KEY)], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.version, self.fake.state.permissions = "v3.4.1", GRANTS
        self.reader = immich.ManagedReader(immich.Client(self.fake.url, ADMIN_KEY, timeout=5), PERSON_KEY, OWNER, access="import")
        self.opened = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.opened.close)
        self.paused = []

    def resource(self, key, data, intended, filename=FILENAME, compound=None, expected=None):
        with self.engine.begin() as connection:
            receipt_id = connection.execute(insert(ManagedImportReceipt).values(
                intent_id=1, resource_key=key, compound_key=compound or key, source_sha1=sha1(data), expected_bytes=len(data),
                expected_metadata=expected or snapshot(intended), updated_at=1.0)).inserted_primary_key[0]
        return Resource(receipt_id, lambda: immich.UploadSource(io.BytesIO(data), len(data), sha1(data)), filename)

    def complete(self, resource, **values):
        return complete_receipt(self.opened, self.reader, resource, NOW, pause=self.paused.append, **values)

    def commit(self, compound):
        return managed_metadata.commit_compound(self.opened, self.reader, 1, compound, NOW)

    def row(self, resource):
        receipt = ManagedImportReceipt
        with self.engine.connect() as connection:
            return connection.execute(select(receipt.state, receipt.metadata_hold, receipt.upload_outcome, receipt.asset_id, receipt.metadata_evidence)
                                      .where(receipt.id == resource.receipt_id)).one()

    def asset(self, data):
        return next(asset for asset in self.fake.state.assets if asset.data == data)

    def uploads(self):
        return self.fake.requests().count(("POST", "/api/assets"))

    def assert_only_reads_and_uploads(self):
        self.assertEqual([f"{m} {p}" for m, p in self.fake.requests() if not ALLOWED.fullmatch(f"{m} {p}")], [])

    def test_a_new_photo_carries_only_the_fields_it_lacks_and_commits_only_after_extraction_matches(self):
        data, tags = photo("new", "2019:07:04 14:30:15", "+02:00", ROME)
        intended = intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE")
        self.assertEqual((intended.sidecar, intended.taken_utc, intended.offset), (((xmp.DESCRIPTION, DESCRIBED),), SUMMER, 120))
        self.assertEqual((intended.taken_from, intended.place_from, intended.description_from, intended.hold), ("media", "media", "sidecar", None))
        self.assertEqual(managed_metadata.intended_of(snapshot(intended)), intended)
        item = self.resource("part/new", data, intended)
        self.assertEqual(self.complete(item).outcome, "verified")
        state, hold, outcome, asset_id, evidence = self.row(item)
        self.assertEqual((state, hold, outcome, asset_id, json.loads(evidence)["zone"]), ("metadata_verified", None, "created", self.asset(data).id, "UTC+02:00"))
        sent = self.asset(data).sidecar
        self.assertIn(b"A made-up &lt;square&gt; &amp; \"quay\"", sent)
        self.assertNotIn(b"GPSLatitude", sent)
        self.assertNotIn(b"DateTimeOriginal", sent)
        self.assertEqual(self.commit("part/new").outcome, "verified")
        self.assertEqual(self.row(item)[0], "committed")
        self.assertEqual(self.uploads(), 1)
        self.assert_only_reads_and_uploads()

    def test_conflicting_exif_and_xmp_must_show_the_xmp_date_and_an_exif_date_that_wins_stays_pending(self):
        google = xmp.GoogleMetadata(*ROME, utc("2020-01-04T12:00:00"), None)
        data, tags = photo("conflict", "2020:01:01 11:00:00", "+01:00", ROME)
        intended = intend(tags, google, "IMAGE")
        self.assertEqual((intended.taken_from, intended.taken_utc, intended.offset), ("sidecar", utc("2020-01-04T12:00:00"), 60))
        self.assertEqual(self.complete(self.resource("part/conflict", data, intended)).outcome, "verified")
        self.assertIn(b'exif:DateTimeOriginal="2020-01-04T13:00:00+01:00"', self.asset(data).sidecar)
        lost, tags = photo("exif-wins", "2020:01:01 11:00:00", "+01:00", ROME)
        item = self.resource("part/exif-wins", lost, intend(tags, google, "IMAGE"))
        self.fake.state.extraction_delay = 600
        self.assertEqual(self.complete(item).reason, managed_metadata.REASONS["not_extracted"])
        self.assertEqual(self.row(item)[:2], ("returned", None))
        uploaded = self.asset(lost)
        uploaded.exif["dateTimeOriginal"], uploaded.ready_at = "2020-01-01T10:00:00Z", 0.0
        self.assertEqual(self.complete(item).reason, managed_metadata.REASONS["mismatch"])
        self.assertEqual(self.commit("part/exif-wins").outcome, "pending")
        self.assertEqual(self.row(item)[:3], ("bytes_verified", "mismatch", "created"))
        agreeing, tags = photo("agrees", "2020:01:01 11:00:00", "+01:00", ROME)
        hour_apart = intend(tags, xmp.GoogleMetadata(*ROME, utc("2020-01-01T11:00:00"), None), "IMAGE")
        self.assertEqual((hour_apart.sidecar, hour_apart.taken_from, hour_apart.taken_utc, hour_apart.offset),
                         (((xmp.CREATED, "2020:01:01 12:00:00+01:00"),), "google", utc("2020-01-01T11:00:00"), 60))
        intended = intend(tags, xmp.GoogleMetadata(*ROME, utc("2020-01-01T10:00:04"), None), "IMAGE")
        self.assertEqual((intended.sidecar, intended.taken_from, intended.taken_utc), ((), "media", utc("2020-01-01T10:00:00")))
        self.fake.state.extraction_delay = 0
        self.assertEqual(self.complete(self.resource("part/agrees", agreeing, intended)).outcome, "verified")
        self.assertIsNone(self.asset(agreeing).sidecar)

    def test_utc_plus_zero_is_a_known_offset_that_verifies(self):
        data, tags = photo("zero", "2021:03:04 05:06:07", "+00:00")
        intended = intend(tags, xmp.GoogleMetadata(None, None, utc("2021-03-04T05:06:07"), None), "IMAGE")
        self.assertEqual((intended.offset, intended.taken_from, intended.hold), (0, "media", None))
        self.assertEqual(self.complete(self.resource("part/zero", data, intended)).outcome, "verified")
        data, tags = photo("accra")
        intended = intend(tags, xmp.GoogleMetadata(*ACCRA, utc("2021-03-04T05:06:07"), None), "IMAGE")
        self.assertEqual((intended.offset, intended.taken_from, intended.place_from), (0, "sidecar", "sidecar"))
        self.assertEqual(self.complete(self.resource("part/accra", data, intended)).outcome, "verified")
        self.assertIn(b'exif:DateTimeOriginal="2021-03-04T05:06:07+00:00"', self.asset(data).sidecar)

    def test_zones_immich_reports_are_read_as_offsets_at_the_instant(self):
        winter, summer = utc("2020-01-04T12:00:00"), SUMMER
        cases = [("UTC", winter, 0), ("UTC+0", winter, 0), ("UTC+00:00", winter, 0), ("UTC+2", winter, 120), ("UTC-03:30", winter, -210), ("UTC+5:45", winter, 345),
                 ("+0100", winter, 60), ("Africa/Accra", winter, 0), ("Europe/Rome", winter, 60), ("Europe/Rome", summer, 120),
                 ("UTC+15", winter, None), ("UTC+2:75", winter, None), ("Not/AZone", winter, None), ("../etc", winter, None), ("", winter, None), (None, winter, None)]
        for zone, instant, offset in cases:
            with self.subTest(zone=zone):
                self.assertEqual(managed_metadata.zone_offset(zone, instant), offset)

    def test_an_unknown_offset_or_no_capture_time_is_held_for_review_before_anything_is_sent(self):
        clock, clock_tags = photo("clock", "2021:03:04 05:06:07")
        bare, bare_tags = photo("bare")
        disagreeing = intend(clock_tags, xmp.GoogleMetadata(None, None, utc("2021-03-04T09:13:07"), None), "IMAGE")
        self.assertEqual((disagreeing.hold, disagreeing.taken_from, disagreeing.taken_utc, disagreeing.offset), (None, "google", utc("2021-03-04T09:13:07"), 0))
        cases = [("wall clock only, a transfer", clock, clock_tags, xmp.GoogleMetadata(None, None, utc("2021-03-04T09:13:07"), None), "unknown_offset"),
                 ("wall clock and no Google time", clock + b"\x01", clock_tags, xmp.GoogleMetadata(None, None, None, None), "unknown_offset"),
                 ("google date out of range", bare, bare_tags, xmp.GoogleMetadata(None, None, utc("2999-03-04T05:06:07"), None), "unknown_offset"),
                 ("no date at all", bare + b"\x00", bare_tags, xmp.GoogleMetadata(*ROME, None, DESCRIBED), "no_instant")]
        for name, data, tags, google, hold in cases:
            with self.subTest(name):
                intended = intend(tags, google, "IMAGE", google_clock="transfer" not in name)
                self.assertEqual((intended.hold, intended.offset, json.loads(snapshot(intended))["offset"]), (hold, None, None))
                item = self.resource(name, data, intended)
                report = self.complete(item)
                self.assertEqual((report.outcome, report.reason), ("held", managed_metadata.REASONS[hold]))
                self.assertEqual(self.row(item)[:2], ("prepared", hold))
        self.assertEqual(self.fake.requests(), [])
        quicktime = {"QuickTime:CreateDate": "2019:07:04 12:30:15"}
        placed = intend(quicktime, xmp.GoogleMetadata(*ROME, SUMMER, None), "VIDEO")
        self.assertEqual((placed.taken_utc, placed.offset, placed.taken_from, placed.place_from, placed.hold), (SUMMER, 120, "media", "sidecar", None))
        apart = intend(quicktime, xmp.GoogleMetadata(None, None, SUMMER + 5, None), "VIDEO")
        self.assertEqual((apart.taken_utc, apart.offset, apart.taken_from, apart.hold), (SUMMER + 5, 0, "google", None))
        own = intend(quicktime, xmp.GoogleMetadata(None, None, None, None), "VIDEO")
        self.assertEqual((own.taken_utc, own.offset, own.taken_from, own.hold), (SUMMER, 0, "file_utc", None))
        agreeing = intend(quicktime, xmp.GoogleMetadata(None, None, SUMMER + 4, None), "VIDEO")
        self.assertEqual((agreeing.taken_utc, agreeing.offset, agreeing.taken_from, agreeing.hold), (SUMMER + 4, 0, "google", None))

    def test_a_wall_clock_that_agrees_with_googles_instant_takes_their_difference_and_one_that_disagrees_takes_googles_instant(self):
        data, tags = photo("agreed-clock", "2019:07:04 14:30:15")
        intended = intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE")
        self.assertEqual((intended.taken_utc, intended.offset, intended.taken_from, intended.place_from, intended.hold), (SUMMER, 120, "sidecar_offset", "sidecar", None))
        self.assertEqual((managed_metadata.intended_of(snapshot(intended)), set(dict(intended.sidecar))), (intended, {xmp.LATITUDE, xmp.LONGITUDE}))
        for google, corrects, offset in ((xmp.GoogleMetadata(*ROME, SUMMER + 420, None), True, 120), (xmp.GoogleMetadata(*ROME, SUMMER, None), False, 120),
                                         (xmp.GoogleMetadata(None, None, SUMMER, None), False, 120), (xmp.GoogleMetadata(*ACCRA, SUMMER, None), True, 0)):
            with self.subTest(apart=google.taken_utc - SUMMER, corrects=corrects, place=google.lat):
                found = intend(tags, google, "IMAGE", corrects=corrects)
                self.assertEqual((found.hold, found.taken_from, found.taken_utc, found.offset), (None, "google", google.taken_utc, offset))
                self.assertEqual(managed_metadata.instant_of(managed_metadata.taken_text(found)), google.taken_utc)
        self.assertEqual(intend(tags, xmp.GoogleMetadata(*ROME, None, None), "IMAGE").hold, "unknown_offset")
        item = self.resource("part/agreed-clock", data, intended)
        self.fake.state.extraction_delay = 600
        self.assertEqual(self.complete(item).outcome, "pending")
        uploaded = self.asset(data)
        uploaded.ready_at = 0.0
        self.assertEqual(self.complete(item).reason, managed_metadata.REASONS["mismatch"])
        uploaded.exif |= {"dateTimeOriginal": "2019-07-04T12:30:15.000Z", "timeZone": "Europe/Rome"}
        self.assertEqual((self.complete(item).outcome, self.row(item)[:2]), ("verified", ("metadata_verified", None)))

    def test_with_no_place_googles_instant_gives_the_offset_when_it_is_a_real_zone_and_the_xmp_carries_it(self):
        data, tags = photo("placeless", "2016:04:24 12:01:08")
        for name, google_clock, minutes in (("whole hour", "2016-04-24T17:01:08", -300), ("half hour", "2016-04-24T15:31:08", -210), ("quarter hour", "2016-04-24T06:16:08", 345),
                                            ("westmost", "2016-04-25T00:01:08", -720), ("eastmost", "2016-04-23T22:01:08", 840)):
            with self.subTest(name):
                intended = intend(tags, xmp.GoogleMetadata(None, None, utc(google_clock), None), "IMAGE")
                self.assertEqual((intended.offset, intended.taken_from, intended.taken_utc, intended.place_from, intended.hold),
                                 (minutes, "sidecar_offset", utc(google_clock), None, None))
                created = dict(intended.sidecar)[xmp.CREATED]
                self.assertTrue(created.startswith("2016:04:24 12:01:08") and created.endswith(xmp.offset_text(minutes)))
                self.assertEqual(managed_metadata.intended_of(snapshot(intended)), intended)
        intended = intend(tags, xmp.GoogleMetadata(None, None, utc("2016-04-24T17:01:08"), None), "IMAGE")
        item = self.resource("part/placeless", data, intended)
        self.assertEqual(self.complete(item).outcome, "verified")
        self.assertEqual(self.row(item)[:2], ("metadata_verified", None))
        self.assertIn(b'exif:DateTimeOriginal="2016-04-24T12:01:08-05:00"', self.asset(data).sidecar)

    def test_with_no_place_a_clock_that_is_no_real_zone_from_google_takes_googles_instant_as_utc_and_is_held_only_without_one(self):
        _, tags = photo("placeless-held", "2016:04:24 12:01:08")
        cases = [("not a quarter hour", xmp.GoogleMetadata(None, None, utc("2016-04-24T17:08:08"), None), True),
                 ("east of +14:00", xmp.GoogleMetadata(None, None, utc("2016-04-23T21:01:08"), None), True),
                 ("west of -12:00", xmp.GoogleMetadata(None, None, utc("2016-04-25T01:01:08"), None), True),
                 ("a few seconds off", xmp.GoogleMetadata(None, None, utc("2016-04-24T17:01:30"), None), True),
                 ("no Google instant", xmp.GoogleMetadata(None, None, None, "a caption"), True),
                 ("a sidecar borrowed from the still", xmp.GoogleMetadata(None, None, utc("2016-04-24T17:01:08"), None), False)]
        for name, google, corrects in cases:
            with self.subTest(name):
                intended = intend(tags, google, "IMAGE", corrects=corrects)
                if google.taken_utc is None:
                    self.assertEqual((intended.hold, intended.offset, intended.taken_utc, xmp.CREATED in dict(intended.sidecar)), ("unknown_offset", None, None, False))
                    continue
                offset = -300 if "borrowed" in name else 0
                self.assertEqual((intended.hold, intended.taken_from, intended.offset, intended.taken_utc), (None, "google", offset, google.taken_utc))
                self.assertEqual(dict(intended.sidecar)[xmp.CREATED], xmp.created_text(google.taken_utc, None, None, offset))

    def test_with_a_place_the_places_zone_confirms_the_clocks_offset_or_gives_the_offset_of_googles_instant(self):
        _, tags = photo("placed-held", "2016:04:24 12:01:08")
        agreeing = intend(tags, xmp.GoogleMetadata(*ROME, utc("2016-04-24T10:01:08"), None), "IMAGE")
        self.assertEqual((agreeing.offset, agreeing.taken_from, agreeing.hold, xmp.CREATED in dict(agreeing.sidecar)), (120, "sidecar_offset", None, False))
        for place, offset in ((ACCRA, 0), ((40.7128, -74.0060), -240)):
            with self.subTest(place=place):
                found = intend(tags, xmp.GoogleMetadata(*place, utc("2016-04-24T10:01:08"), None), "IMAGE")
                self.assertEqual((found.hold, found.offset, found.taken_utc, found.taken_from), (None, offset, utc("2016-04-24T10:01:08"), "google"))

    def test_a_description_xml_cannot_carry_is_stored_escaped_and_held_unwritable_before_anything_is_sent(self):
        data, tags = photo("unwritable", "2019:07:04 14:30:15", "+02:00", ROME)
        for number, text in enumerate(("made-up \x01 caption", "made-up \ud800 caption", "made-up \ufffe caption")):
            with self.subTest(code=hex(ord(text[8]))):
                intended = intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, text), "IMAGE")
                stored = snapshot(intended)
                self.assertEqual((intended.hold, intended.description, stored.isascii(), managed_metadata.intended_of(stored)), ("unwritable", text, True, intended))
                item = self.resource(f"part/unwritable-{number}", data, intended)
                self.assertEqual((self.complete(item).outcome, self.row(item)[:2]), ("held", ("prepared", "unwritable")))
        self.assertEqual(self.fake.requests(), [])

    def test_a_date_created_tag_is_no_capture_date_as_in_the_index_so_googles_instant_is_written_or_held(self):
        data, _ = photo("date-created")
        created = {"XMP-photoshop:DateCreated": "2019:07:04 14:30:15+02:00"}
        intended = intend(created, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE")
        self.assertEqual((intended.hold, intended.taken_utc, intended.offset, intended.taken_from, dict(intended.sidecar)[xmp.CREATED]),
                         (None, SUMMER, 120, "sidecar", "2019:07:04 14:30:15+02:00"))
        self.assertEqual(self.complete(self.resource("part/date-created", data, intended)).outcome, "verified")
        conflicting = intend(created, xmp.GoogleMetadata(*ROME, SUMMER + 3 * 86400, None), "IMAGE")
        self.assertEqual((conflicting.taken_utc, conflicting.offset, conflicting.taken_from), (SUMMER + 3 * 86400, 120, "sidecar"))
        for own, google, hold in ((created, xmp.GoogleMetadata(None, None, utc("2999-07-04T12:30:15"), None), "unknown_offset"),
                                  ({"IPTC:DateCreated": "2019:07:04"}, xmp.GoogleMetadata(None, None, 0.0, None), "unknown_offset"),
                                  ({"IPTC:DateCreated": "2019:07:04"}, xmp.GoogleMetadata(*ROME, None, None), "no_instant")):
            with self.subTest(own=own, placed=google.lat is not None):
                found = intend(own, google, "IMAGE")
                self.assertEqual((found.hold, found.offset, found.taken_utc), (hold, None, None))
        for own in (created, {"IPTC:DateCreated": "2019:07:04"}):
            with self.subTest(own=own, automatic=True):
                found = intend(own, xmp.GoogleMetadata(None, None, SUMMER, None), "IMAGE")
                self.assertEqual((found.hold, found.offset, found.taken_utc, found.taken_from), (None, 0, SUMMER, "google"))

    def test_a_time_resolved_at_a_position_takes_googles_instant_at_the_place_immich_sees_and_is_held_only_without_one(self):
        near = (45.4400, 12.3300)
        data, clock = photo("moved", "2019:07:04 14:30:15", None, ROME)
        found = [intend(clock, xmp.GoogleMetadata(*place, SUMMER, None), "IMAGE") for place in (ROME, near, ACCRA)]
        self.assertEqual([(intended.hold, intended.taken_utc, intended.offset, intended.place_from, intended.taken_from) for intended in found],
                         [(None, SUMMER, 120, "media", "media"), (None, SUMMER, 120, "sidecar", "media"), (None, SUMMER, 0, "sidecar", "google")])
        self.assertEqual(dict(found[2].sidecar)[xmp.CREATED], "2019:07:04 12:30:15+00:00")
        found[2] = intend(clock, xmp.GoogleMetadata(*ACCRA, None, None), "IMAGE")
        self.assertEqual((found[2].hold, found[2].taken_utc, found[2].offset), ("unknown_offset", None, None))
        moved = self.resource("part/moved", data, found[2])
        self.assertEqual((self.complete(moved).outcome, self.fake.requests()), ("held", []))

    def test_a_quicktime_instant_takes_the_offset_of_the_place_immich_sees(self):
        quicktime = {"QuickTime:CreateDate": "2019:07:04 12:30:15", "Composite:GPSLatitude": ROME[0], "Composite:GPSLongitude": ROME[1]}
        found = [intend(quicktime, xmp.GoogleMetadata(*place, SUMMER, None), "VIDEO") for place in (ROME, (45.4400, 12.3300), ACCRA)]
        self.assertEqual([(intended.hold, intended.taken_utc, intended.offset, intended.place_from) for intended in found],
                         [(None, SUMMER, 120, "media"), (None, SUMMER, 120, "sidecar"), (None, SUMMER, 0, "sidecar")])

    def test_a_missing_description_stays_missing_and_an_intended_one_must_be_extracted(self):
        data, tags = photo("plain", "2019:07:04 14:30:15", "+02:00", ROME)
        intended = intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE")
        self.assertEqual((intended.description, intended.sidecar), (None, ()))
        self.assertEqual(self.complete(self.resource("part/plain", data, intended)).outcome, "verified")
        own, tags = photo("own-description", "2019:07:04 14:30:15", "+02:00", ROME, "A made-up caption")
        intended = intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE")
        self.assertEqual((intended.description, intended.description_from, intended.sidecar), ("A made-up caption", "media", ()))
        self.assertEqual(self.complete(self.resource("part/own", own, intended)).outcome, "verified")
        blank, tags = photo("blank", "2019:07:04 14:30:15", "+02:00", ROME)
        item = self.resource("part/blank", blank, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE"))
        self.fake.state.extraction_delay = 600
        self.complete(item)
        self.asset(blank).exif["description"], self.asset(blank).ready_at = "", 0.0
        self.assertEqual(self.complete(item).reason, managed_metadata.REASONS["mismatch"])
        self.assertEqual(self.row(item)[:2], ("bytes_verified", "mismatch"))

    def test_a_duplicate_that_lacks_the_intended_metadata_is_recorded_not_enriched_and_never_changed(self):
        data, tags = photo("dup", "2019:07:04 14:30:15", "+02:00", ROME)
        self.fake.add_asset(FakeAsset(EXISTING, OWNER, data, exif=extract(data, None), metadata=()))
        item = self.resource("part/dup", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE"))
        self.assertEqual(self.complete(item).reason, managed_metadata.REASONS["not_enriched"])
        self.assertEqual(self.row(item)[:4], ("bytes_verified", "not_enriched", "duplicate", EXISTING))
        self.assertEqual((len(self.fake.state.assets), self.fake.state.assets[0].exif["description"], self.fake.state.assets[0].sidecar), (1, None, None))
        self.assertEqual(self.commit("part/dup").outcome, "pending")
        again = self.resource("part/dup-plain", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE"))
        self.assertEqual(self.complete(again).outcome, "verified")
        self.assert_only_reads_and_uploads()

    def live_photo(self, compound="part/live"):
        google = xmp.GoogleMetadata(*ROME, SUMMER, None)
        video = b"generated live photo video bytes"
        still, tags = photo("live-still", "2019:07:04 14:30:15", "+02:00", ROME)
        video_intent = intend({}, google, "VIDEO", "live_video", corrects=False)
        self.assertEqual((video_intent.taken_from, video_intent.place_from), ("sidecar", "sidecar"))
        return (self.resource(f"{compound}/video", video, video_intent, VIDEO_NAME, compound),
                self.resource(f"{compound}/still", still, intend(tags, google, "IMAGE", "live_still"), FILENAME, compound), video, still)

    def test_a_live_photo_sends_its_video_first_and_resumes_after_an_interruption_between_the_halves(self):
        video, still, video_data, still_data = self.live_photo()
        sent = []

        def still_fails(method, path, slug):
            if (method, path) == ("POST", "/api/assets"):
                sent.append(path)
                return 503 if len(sent) > 1 else None
            return None
        self.fake.state.intercept = still_fails
        self.assertEqual(complete_live_photo(self.opened, self.reader, video, still, NOW, self.paused.append).outcome, "pending")
        self.assertEqual((self.row(video)[0], self.row(still)[0], len(self.fake.state.assets)), ("metadata_verified", "outcome_unknown", 1))
        self.fake.state.intercept = None
        self.assertEqual(complete_live_photo(self.opened, self.reader, video, still, NOW, self.paused.append).outcome, "verified")
        moving, stored = self.asset(video_data), self.asset(still_data)
        self.assertEqual((len(self.fake.state.assets), self.uploads()), (2, 1 + managed_upload.MAX_SENDS + 1))
        self.assertEqual((stored.live_video_id, moving.visibility, moving.kind), (moving.id, "hidden", "VIDEO"))
        self.assertEqual((self.row(video)[0], self.row(still)[0]), ("committed", "committed"))

    def test_a_frozen_live_photo_commits_only_while_its_receipts_equal_its_members_and_records_when(self):
        with self.engine.begin() as connection:
            connection.execute(update(ManagedImportIntent).values(resource_manifest=managed_manifest.TAKEOUT))
        google = xmp.GoogleMetadata(*ROME, SUMMER, None)
        video_data, (still_data, tags) = b"generated frozen live video bytes", photo("frozen-still", "2019:07:04 14:30:15", "+02:00", ROME)
        halves = [managed_compound.Planned("takeout-entry:1", "live_still", sha1(still_data), len(still_data), intend(tags, google, "IMAGE", "live_still")),
                  managed_compound.Planned("takeout-entry:2", "live_video", sha1(video_data), len(video_data), intend({}, google, "VIDEO", "live_video", corrects=False))]
        frozen = managed_compound.freeze(self.opened, 1, "takeout-live:1", halves, NOW, lambda: True)

        def resource(key, data, name):
            return Resource(frozen.receipts[key], lambda: immich.UploadSource(io.BytesIO(data), len(data), sha1(data)), name)
        video, still = resource("takeout-entry:2", video_data, VIDEO_NAME), resource("takeout-entry:1", still_data, FILENAME)
        self.assertEqual(self.complete(video).outcome, "verified")
        live_id = self.row(video)[3]
        self.assertEqual(complete_receipt(self.opened, self.reader, still, NOW, self.paused.append, live_id).outcome, "verified")
        member = ManagedCompoundMember
        with self.engine.begin() as connection:
            connection.execute(update(member).where(member.role == "live_video").values(source_sha1="c" * 40))
        self.assertEqual((self.commit("takeout-live:1").outcome, self.row(video)[0], self.row(still)[0]), ("pending", "metadata_verified", "metadata_verified"))
        with self.engine.begin() as connection:
            connection.execute(update(member).where(member.role == "live_video").values(source_sha1=sha1(video_data)))
        self.assertEqual(self.commit("takeout-live:1").outcome, "verified")
        with self.engine.connect() as connection:
            self.assertEqual(connection.execute(select(ManagedCompound.committed_at)).scalar_one(), NOW)
        self.assertEqual((self.row(video)[0], self.row(still)[0]), ("committed", "committed"))
        self.assert_only_reads_and_uploads()

    def test_a_still_is_never_sent_before_its_video_and_an_unlinked_still_never_commits(self):
        video, still, _, still_data = self.live_photo()
        self.assertEqual(self.complete(still).outcome, "pending")
        self.fake.state.intercept = lambda method, path, slug: 400 if (method, path) == ("POST", "/api/assets") else None
        self.assertEqual(complete_live_photo(self.opened, self.reader, video, still, NOW).outcome, "pending")
        self.assertEqual((self.uploads(), self.row(still)[0]), (1, "prepared"))
        self.fake.state.intercept = None
        self.fake.add_asset(FakeAsset(EXISTING, OWNER, still_data, metadata=()))
        report = complete_live_photo(self.opened, self.reader, video, still, NOW, self.paused.append)
        self.assertEqual(report.reason, managed_metadata.REASONS["not_linked"])
        self.assertEqual((self.row(video)[0], self.row(still)[:2]), ("metadata_verified", ("bytes_verified", "not_linked")))
        self.assertEqual(self.commit("part/live").outcome, "pending")
        self.assertEqual(complete_live_photo(self.opened, self.reader, still, video, NOW).outcome, "pending")

    def test_raw_and_jpeg_stay_two_unlinked_assets_that_commit_only_together(self):
        google = xmp.GoogleMetadata(*ROME, SUMMER, None)
        raw_data, (jpeg_data, tags) = b"generated raw sensor bytes", photo("raw-jpeg", "2019:07:04 14:30:15", "+02:00", ROME)
        raw = self.resource("part/shot/raw", raw_data, intend({}, google, "IMAGE"), RAW_NAME, "part/shot")
        jpeg = self.resource("part/shot/jpeg", jpeg_data, intend(tags, google, "IMAGE"), FILENAME, "part/shot")
        self.assertEqual(self.complete(raw).outcome, "verified")
        self.assertEqual((self.commit("part/shot").outcome, self.row(raw)[0]), ("pending", "metadata_verified"))
        self.assertEqual(self.complete(jpeg).outcome, "verified")
        self.assertEqual(self.commit("part/shot").outcome, "verified")
        self.assertEqual({self.row(raw)[0], self.row(jpeg)[0]}, {"committed"})
        self.assertEqual([(asset.kind, asset.live_video_id) for asset in self.fake.state.assets], [("IMAGE", None), ("IMAGE", None)])
        self.assertEqual(self.commit("part/shot").outcome, "verified")
        self.assertEqual(self.commit("part/none").outcome, "pending")

    def test_an_item_whose_asset_changed_after_verification_or_whose_members_do_not_fit_never_commits(self):
        data, tags = photo("later", "2019:07:04 14:30:15", "+02:00", ROME)
        intended = intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE")
        item = self.resource("part/later", data, intended)
        self.assertEqual(self.complete(item).outcome, "verified")
        uploaded = self.asset(data)
        for change, outcome in (({"trashed": True}, "unusable"), ({"checksum": "AAAAAAAAAAAAAAAAAAAAAAAAAAA="}, "unusable"), ({}, "pending")):
            uploaded.trashed, uploaded.checksum = change.get("trashed", False), change.get("checksum")
            if not change:
                with self.engine.begin() as connection:
                    connection.execute(update(ManagedImportReceipt).values(expected_metadata=snapshot(dataclasses.replace(intended, role="live_still"))))
            with self.subTest(change=change):
                self.assertEqual((self.commit("part/later").outcome, self.row(item)[0]), (outcome, "metadata_verified"))

    def commit_while(self, name, change):
        data, tags = photo(name, "2019:07:04 14:30:15", "+02:00", ROME)
        intended = intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE")
        item = self.resource(f"{name}/one", data, intended, compound=name)
        self.assertEqual(self.complete(item).outcome, "verified")
        real = immich.ManagedReader.get_asset

        def meanwhile(reader, asset_id):
            change(item, data, intended)
            return real(reader, asset_id)
        with mock.patch.object(immich.ManagedReader, "get_asset", autospec=True, side_effect=meanwhile):
            return item, self.commit(name)

    def test_a_commit_that_finds_the_item_changed_under_it_commits_nothing(self):
        def appears(item, data, intended):
            self.resource("appears/late", data + b"late", intended, compound="appears")

        def committed_elsewhere(item, data, intended):
            with self.engine.begin() as connection:
                connection.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == item.receipt_id).values(state="committed", committed_at=2.0))
        item, report = self.commit_while("appears", appears)
        self.assertEqual((report.reason, self.row(item)[0]), ("the item changed while it was checked", "metadata_verified"))
        item, report = self.commit_while("elsewhere", committed_elsewhere)
        with self.engine.connect() as connection:
            stamped = connection.execute(select(ManagedImportReceipt.committed_at).where(ManagedImportReceipt.id == item.receipt_id)).scalar_one()
        self.assertEqual((report.reason, stamped), ("the item changed while it was checked", 2.0))

    def test_no_receipt_is_complete_on_a_201_alone_and_extraction_is_polled_a_bounded_number_of_times(self):
        data, tags = photo("slow", "2019:07:04 14:30:15", "+02:00", ROME)
        item = self.resource("part/slow", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE"))
        self.fake.state.extraction_delay = 600
        self.assertEqual(self.complete(item).outcome, "pending")
        self.assertEqual(self.row(item)[:3], ("returned", None, "created"))
        self.assertEqual(self.paused, [managed_metadata.POLL_SECONDS] * (managed_metadata.POLLS - 1))
        self.assertEqual(self.commit("part/slow").outcome, "pending")
        self.asset(data).ready_at = 0.0
        self.assertEqual(self.complete(item).outcome, "verified")
        self.assertEqual((self.uploads(), self.commit("part/slow").outcome, self.row(item)[0]), (1, "verified", "committed"))

    def test_an_asset_that_goes_away_or_cannot_be_read_after_upload_is_never_verified(self):
        data, tags = photo("gone", "2019:07:04 14:30:15", "+02:00", ROME)
        item = self.resource("part/gone", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE"))
        self.fake.state.extraction_delay = 600
        self.complete(item)
        self.fake.state.intercept = lambda method, path, slug: 500 if method == "GET" and path.startswith("/api/assets/") else None
        self.assertEqual(self.complete(item).outcome, "pending")
        self.fake.state.intercept = None
        self.asset(data).trashed = True
        self.assertEqual(self.complete(item).outcome, "unusable")
        self.assertEqual((self.row(item)[0], self.asset(data).trashed), ("returned", True))
        self.assert_only_reads_and_uploads()

    def bytes_verified_with_a_differing_description(self, name):
        data, tags = photo(name, "2019:07:04 14:30:15", "+02:00", ROME)
        item = self.resource(f"part/{name}", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE"))
        self.fake.state.extraction_delay = 600
        self.complete(item)
        asset = self.asset(data)
        asset.ready_at, asset.exif["description"] = 0.0, None
        self.assertEqual(self.complete(item).reason, managed_metadata.REASONS["mismatch"])
        self.assertEqual(self.row(item)[:2], ("bytes_verified", "mismatch"))
        return item, data, asset

    def test_an_asset_that_stops_being_usable_at_the_metadata_step_is_held_unusable_with_the_kind_of_its_last_read(self):
        changes = (("trashed", {"trashed": True}), ("offline", {"offline": True}), ("external", {"library_id": "lib-jo"}),
                   ("other_owner", {"owner_id": "22222222-2222-4222-8222-222222222222"}), ("other_bytes", {"checksum": "AAAAAAAAAAAAAAAAAAAAAAAAAAA="}))
        for kind, change in changes:
            with self.subTest(kind):
                item, _data, asset = self.bytes_verified_with_a_differing_description(f"step-{kind}")
                for name, value in change.items():
                    setattr(asset, name, value)
                self.fake.state.shared.add(asset.id)
                self.assertEqual(self.complete(item).outcome, "unusable")
                hold = "declined" if kind == "trashed" else "unusable"
                self.assertEqual((self.row(item)[:2], self.stored_facts(item)), (("bytes_verified", hold), (hold, {"kind": kind})))
        self.assert_only_reads_and_uploads()

    def test_an_asset_that_cannot_be_read_at_the_metadata_step_stays_pending_and_is_never_verified_or_changed(self):
        item, _data, asset = self.bytes_verified_with_a_differing_description("step-failing")
        before = self.row(item)
        self.fake.state.intercept = lambda method, path, slug: 500 if method == "GET" and re.fullmatch(r"/api/assets/[0-9a-f-]{36}", path) else None
        report = self.complete(item)
        self.assertEqual((report.outcome, report.reason), ("pending", "Immich's extracted metadata could not be read"))
        self.assertEqual(self.row(item), before)
        self.fake.state.intercept = None
        self.fake.mode("down")
        self.assertEqual(self.complete(item).outcome, "pending")
        self.assertEqual(self.row(item), before)
        self.fake.mode("ok")
        asset.trashed = True
        self.assertEqual(self.complete(item).outcome, "unusable")
        self.assertEqual((self.row(item)[0], asset.trashed), ("bytes_verified", True))

    def test_intended_metadata_that_is_unreadable_or_invents_nothing_to_check_is_never_sent(self):
        data, tags = photo("unread", "2019:07:04 14:30:15", "+02:00", ROME)
        held_offset = json.loads(snapshot(intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE"))) | {"offset": None}
        for number, expected in enumerate(("{}", "not json", json.dumps(held_offset), json.dumps(held_offset | {"offset": 120, "sidecar": {"XMP-dc:Title": "x"}}))):
            with self.subTest(expected=expected[:20]):
                self.assertEqual(self.complete(self.resource(f"part/unread-{number}", data, None, expected=expected)).outcome, "pending")
        self.assertEqual(self.fake.requests(), [])

    def stored_facts(self, resource):
        with self.engine.connect() as connection:
            hold, facts = connection.execute(select(ManagedImportReceipt.metadata_hold, ManagedImportReceipt.hold_facts)
                                             .where(ManagedImportReceipt.id == resource.receipt_id)).one()
        return hold, None if facts is None else json.loads(facts)

    def test_an_asset_that_stops_being_usable_is_held_unusable_with_the_kind_of_its_last_read_and_is_never_changed(self):
        changes = (("trashed", {"trashed": True}), ("offline", {"offline": True}), ("external", {"library_id": "lib-jo"}),
                   ("other_owner", {"owner_id": "22222222-2222-4222-8222-222222222222"}), ("other_bytes", {"checksum": "AAAAAAAAAAAAAAAAAAAAAAAAAAA="}))
        self.fake.state.extraction_delay = 600
        for kind, change in changes:
            with self.subTest(kind):
                data, tags = photo(f"unusable-{kind}", "2019:07:04 14:30:15", "+02:00", ROME)
                item = self.resource(f"part/unusable-{kind}", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE"))
                self.assertEqual(self.complete(item).outcome, "pending")
                asset = self.asset(data)
                for name, value in change.items():
                    setattr(asset, name, value)
                self.fake.state.shared.add(asset.id)
                self.assertEqual(self.complete(item).outcome, "unusable")
                hold = "declined" if kind == "trashed" else "unusable"
                self.assertEqual((self.row(item)[:2], self.stored_facts(item)), (("returned", hold), (hold, {"kind": kind})))
        self.assert_only_reads_and_uploads()

    def test_a_duplicate_that_is_unusable_on_the_read_back_and_a_member_that_goes_away_at_the_commit_are_held_the_same_way(self):
        data, tags = photo("dup-trashed", "2019:07:04 14:30:15", "+02:00", ROME)
        self.fake.add_asset(FakeAsset(EXISTING, OWNER, data, trashed=True))
        item = self.resource("part/dup-trashed", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE"))
        self.assertEqual(self.complete(item).outcome, "unusable")
        self.assertEqual((self.row(item)[:2], self.stored_facts(item)), (("returned", "declined"), ("declined", {"kind": "trashed"})))
        later, later_tags = photo("later-offline", "2019:07:04 14:30:15", "+02:00", ROME)
        member = self.resource("part/later-offline", later, intend(later_tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE"))
        self.assertEqual(self.complete(member).outcome, "verified")
        self.asset(later).offline = True
        self.assertEqual(self.commit("part/later-offline").outcome, "unusable")
        self.assertEqual((self.row(member)[:2], self.stored_facts(member)), (("metadata_verified", "unusable"), ("unusable", {"kind": "offline"})))
        self.assert_only_reads_and_uploads()

    def test_a_hold_that_clears_clears_its_facts(self):
        data, tags = photo("clears", "2019:07:04 14:30:15", "+02:00", ROME)
        item = self.resource("part/clears", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE"))
        self.fake.state.extraction_delay = 600
        self.complete(item)
        self.asset(data).ready_at = 0.0
        self.asset(data).exif["description"] = None
        self.assertEqual(self.complete(item).reason, managed_metadata.REASONS["mismatch"])
        hold, facts = self.stored_facts(item)
        self.assertEqual((hold, facts["differs"]), ("mismatch", ["description"]))
        self.asset(data).exif["description"] = DESCRIBED
        self.assertEqual((self.complete(item).outcome, self.stored_facts(item)), ("verified", (None, None)))

    def test_a_duplicate_that_lacks_something_records_which_fields_differ_with_both_times_and_no_coordinates_or_text(self):
        data, tags = photo("dup-facts", "2019:07:04 14:30:15", "+02:00", ROME)
        self.fake.add_asset(FakeAsset(EXISTING, OWNER, data, exif=extract(data, None), metadata=()))
        item = self.resource("part/dup-facts", data, intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE"))
        self.assertEqual(self.complete(item).reason, managed_metadata.REASONS["not_enriched"])
        hold, facts = self.stored_facts(item)
        self.assertEqual((hold, facts["differs"], facts["intended_taken"], facts["intended_offset"]), ("not_enriched", ["description"], "2019-07-04T14:30:15+02:00", 120))
        self.assertEqual(facts["immich_offset"], 120)
        self.assertEqual(set(facts), {"differs", "immich_taken", "immich_offset", "intended_taken", "intended_offset"})
        with self.engine.connect() as connection:
            raw = connection.execute(select(ManagedImportReceipt.hold_facts)).scalar_one()
        for hidden in (DESCRIBED, "45.43", "12.33"):
            self.assertNotIn(hidden, raw)
        self.assertTrue(raw.isascii())

    def test_the_facts_of_a_hold_before_upload_are_the_clock_googles_instant_and_whether_a_place_is_known_never_a_coordinate_or_an_offset(self):
        _, clock_tags = photo("facts-clock", "2021:03:04 05:06:07")
        _, bare_tags = photo("facts-bare")
        google = xmp.GoogleMetadata(None, None, utc("2021-03-04T09:13:07"), None)
        held = managed_metadata.held_facts(clock_tags, google, intend(clock_tags, google, "IMAGE", google_clock=False))
        self.assertEqual(json.loads(held), {"wall_clock": "2021-03-04T05:06:07", "file_utc": None, "google_utc": utc("2021-03-04T09:13:07"), "place_known": False,
                                            "description_length": None, "description_unwritable": False})
        nothing = managed_metadata.held_facts(bare_tags, xmp.GoogleMetadata(*ROME, None, None), intend(bare_tags, xmp.GoogleMetadata(*ROME, None, None), "IMAGE"))
        self.assertEqual(json.loads(nothing), {"wall_clock": None, "file_utc": None, "google_utc": None, "place_known": True,
                                               "description_length": None, "description_unwritable": False})
        video_tags = {"QuickTime:CreateDate": "2019:07:04 12:30:15"}
        video = dataclasses.replace(intend(video_tags, xmp.GoogleMetadata(None, None, SUMMER + 3600, None), "VIDEO", google_clock=False), hold="unknown_offset")
        self.assertEqual(json.loads(managed_metadata.held_facts(video_tags, xmp.GoogleMetadata(None, None, SUMMER + 3600, None), video))["file_utc"], SUMMER)
        text = "made-up \ud800 caption"
        unwritable_google = xmp.GoogleMetadata(*ROME, SUMMER, text)
        _, ok_tags = photo("facts-text", "2019:07:04 14:30:15", "+02:00", ROME)
        unwritable = managed_metadata.held_facts(ok_tags, unwritable_google, intend(ok_tags, unwritable_google, "IMAGE"))
        self.assertEqual((json.loads(unwritable)["description_length"], json.loads(unwritable)["description_unwritable"], unwritable.isascii()), (len(text), True, True))
        for raw in (held, nothing, unwritable):
            self.assertNotIn("45.43", raw)
            self.assertNotIn("offset", raw)
        fine = intend(ok_tags, xmp.GoogleMetadata(*ROME, SUMMER, None), "IMAGE")
        self.assertIsNone(managed_metadata.held_facts(ok_tags, xmp.GoogleMetadata(*ROME, SUMMER, None), fine))

    def test_no_key_address_or_filename_reaches_logs_reports_or_the_database(self):
        replies = []
        with no_leaks(self, PERSON_KEY, ADMIN_KEY, FILENAME, VIDEO_NAME, self.fake.url, database=self.engine, replies=replies):
            video, still, _, _ = self.live_photo()
            replies.append(repr(complete_live_photo(self.opened, self.reader, video, still, NOW, self.paused.append)).encode())
            replies.append(repr(video).encode())
        intended = intend({}, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE")
        for hidden in (DESCRIBED, "45.434", "12.3388"):
            self.assertNotIn(hidden, repr(intended))


if __name__ == "__main__":
    unittest.main()
