import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime

from darkroom.domain import holds, managed_metadata, xmp
from darkroom.domain.ingest import metadata as ingest_metadata, offset_release
from darkroom.domain.managed_metadata import OwnerValues, intend

ROME, ACCRA = (45.4340, 12.3388), (5.6037, -0.1870)
CLOCK = "2016:04:24 12:01:08"
UTC_CLOCK = "2016:04:24 17:01:08"
GOOGLE = "2016-04-24T17:01:08"
ROME_GOOGLE = "2016-04-24T10:01:08"
PLACE = {"Composite:GPSLatitude": ROME[0], "Composite:GPSLongitude": ROME[1]}
OFFSET = {"ExifIFD:OffsetTimeOriginal": "-05:00"}
HELD, DERIVED, FILE, SIDECAR, AUTOMATIC = "unknown_offset", "sidecar_offset", "media", "sidecar", "google"
BORROWED, CREATE_WITH_OFFSET = "a sidecar borrowed from the still", "a CreateDate with the file's own offset"
BORROWED_VIDEO, MODIFY_ONLY, NO_DATE = "a video borrowing its still's sidecar", "only a ModifyDate", "no date at all, Google's instant"
RETRIED_AND_HELD_AGAIN = {BORROWED, BORROWED_VIDEO, CREATE_WITH_OFFSET}


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def google(text=GOOGLE, place=None):
    return xmp.GoogleMetadata(*(place or (None, None)), None if text is None else utc(text), None)


ROWS = [
    ("DateTimeOriginal, Google a whole zone away", {"ExifIFD:DateTimeOriginal": CLOCK}, google(), "IMAGE", True, None, DERIVED, -300),
    ("CreateDate only (what an editor writes), Google a whole zone away", {"ExifIFD:CreateDate": CLOCK}, google(), "IMAGE", True, None, DERIVED, -300),
    ("CreateDate only with a SubSecTime", {"ExifIFD:CreateDate": CLOCK, "ExifIFD:SubSecTimeOriginal": "254"}, google(), "IMAGE", True, None, DERIVED, -300),
    ("CreateDate only, Google a day and more away (a scan date)", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-26T17:01:08"), "IMAGE", True, HELD, None, None),
    ("CreateDate only, not a quarter hour apart", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:08:08"), "IMAGE", True, HELD, None, None),
    ("CreateDate only, a few seconds off", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:01:30"), "IMAGE", True, HELD, None, None),
    ("CreateDate only, four seconds off a whole zone", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:01:12"), "IMAGE", True, None, DERIVED, -300),
    ("CreateDate only, five seconds off a whole zone", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:01:13"), "IMAGE", True, HELD, None, None),
    ("CreateDate only, no Google instant", {"ExifIFD:CreateDate": CLOCK}, google(None), "IMAGE", True, HELD, None, None),
    (BORROWED, {"ExifIFD:CreateDate": CLOCK}, google(), "IMAGE", False, HELD, None, None),
    (CREATE_WITH_OFFSET, {"ExifIFD:CreateDate": CLOCK} | OFFSET, google(), "IMAGE", True, HELD, None, None),
    ("CreateDate only, the file's own place agrees", {"ExifIFD:CreateDate": CLOCK} | PLACE, google(ROME_GOOGLE), "IMAGE", True, None, SIDECAR, 120),
    ("CreateDate only, Google's place agrees", {"ExifIFD:CreateDate": CLOCK}, google(ROME_GOOGLE, ROME), "IMAGE", True, None, SIDECAR, 120),
    ("CreateDate only, Google's place in another zone", {"ExifIFD:CreateDate": CLOCK}, google(ROME_GOOGLE, ACCRA), "IMAGE", True, None, SIDECAR, 0),
    ("DateTimeOriginal, Google's place agrees", {"ExifIFD:DateTimeOriginal": CLOCK}, google(ROME_GOOGLE, ROME), "IMAGE", True, None, DERIVED, 120),
    ("DateTimeOriginal, Google's place in another zone", {"ExifIFD:DateTimeOriginal": CLOCK}, google(ROME_GOOGLE, ACCRA), "IMAGE", True, HELD, None, None),
    ("DateTimeOriginal, Google a day and more away", {"ExifIFD:DateTimeOriginal": CLOCK}, google("2016-04-26T17:01:08"), "IMAGE", True, HELD, None, None),
    ("DateTimeOriginal with the file's own offset", {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET, google(), "IMAGE", True, None, FILE, -300),
    ("DateTimeOriginal with the file's own place", {"ExifIFD:DateTimeOriginal": CLOCK} | PLACE, google(ROME_GOOGLE), "IMAGE", True, None, FILE, 120),
    (MODIFY_ONLY, {"IFD0:ModifyDate": CLOCK}, google(), "IMAGE", True, None, AUTOMATIC, 0),
    (NO_DATE, {}, google(), "IMAGE", True, None, AUTOMATIC, 0),
    ("no date at all, no Google instant", {}, google(None), "IMAGE", True, "no_instant", None, None),
    ("a video with a QuickTime UTC date and no place", {"QuickTime:CreateDate": CLOCK}, google(), "VIDEO", True, HELD, None, None),
    ("a video whose QuickTime UTC date is Google's instant", {"QuickTime:CreateDate": UTC_CLOCK}, google(), "VIDEO", True, None, AUTOMATIC, 0),
    ("a video whose QuickTime UTC date is two seconds from Google's", {"QuickTime:CreateDate": UTC_CLOCK}, google("2016-04-24T17:01:10"), "VIDEO", True, None, AUTOMATIC, 0),
    ("a video whose QuickTime UTC date is four seconds before Google's", {"QuickTime:CreateDate": UTC_CLOCK}, google("2016-04-24T17:01:04"), "VIDEO", True, None, AUTOMATIC, 0),
    ("a video whose QuickTime UTC date is five seconds from Google's", {"QuickTime:CreateDate": UTC_CLOCK}, google("2016-04-24T17:01:13"), "VIDEO", True, HELD, None, None),
    ("a video whose QuickTime UTC date is Google's instant, Google's place in another zone", {"QuickTime:CreateDate": "2016:04:24 10:01:08"}, google(ROME_GOOGLE, ROME), "VIDEO", True, None, FILE, 120),
    ("a video with an EXIF-style CreateDate", {"ExifIFD:CreateDate": CLOCK}, google(), "VIDEO", True, None, DERIVED, -300),
    (BORROWED_VIDEO, {"ExifIFD:CreateDate": CLOCK}, google(), "VIDEO", False, HELD, None, None),
    ("a video with its own Apple date and offset", {"Keys:CreationDate": CLOCK + "-05:00"}, google(), "VIDEO", True, None, FILE, -300),
]


NO_CLOCK_UNUSABLE_GOOGLE = [
    ("only a ModifyDate, Google's instant out of range", {"IFD0:ModifyDate": CLOCK}, google("2999-04-24T17:01:08")),
    ("no date at all, Google's instant out of range", {}, google("2999-04-24T17:01:08")),
    ("no date at all, Google's instant before 1900", {}, google("1850-04-24T17:01:08")),
    ("no date at all, Google's instant zero", {}, xmp.GoogleMetadata(None, None, 0.0, None)),
]


def facts_of(tags, found, kind, corrects):
    intended = intend(tags, found, kind, corrects=corrects)
    return intended, managed_metadata.held_facts(tags, found, intended)


class EveryWayToUnknownOffsetTests(unittest.TestCase):
    def test_each_clock_and_google_instant_combination_ends_as_the_rules_say(self):
        for name, tags, found, kind, corrects, hold, source, offset in ROWS:
            with self.subTest(name):
                intended = intend(tags, found, kind, corrects=corrects)
                self.assertEqual((intended.hold, intended.taken_from, intended.offset), (hold, source, offset))
                self.assertEqual(intended.taken_utc is None, hold is not None)
                created = dict(intended.sidecar).get(xmp.CREATED)
                if source == DERIVED and intended.latitude is None:
                    self.assertTrue(created.startswith("2016:04:24 12:01:08") and created.endswith(xmp.offset_text(offset)))
                if hold is not None:
                    self.assertIsNone(intended.offset)

    def test_the_only_photos_held_that_the_release_would_try_again_are_those_named_here_and_each_is_held_by_a_rule(self):
        for name, tags, found, kind, corrects, *_ in ROWS:
            with self.subTest(name):
                intended, facts = facts_of(tags, found, kind, corrects)
                self.assertEqual(intended.hold == HELD and offset_release.derivable(facts), name in RETRIED_AND_HELD_AGAIN)

    def test_a_file_with_no_clock_and_a_google_instant_that_is_usable_takes_it_as_utc_and_is_never_held(self):
        for name, tags, found, kind, corrects, *_, source, _offset in ROWS:
            if source != AUTOMATIC:
                continue
            with self.subTest(name):
                intended, facts = facts_of(tags, found, kind, corrects)
                self.assertEqual((intended.hold, intended.taken_from, intended.offset, intended.taken_utc, facts), (None, "google", 0, found.taken_utc, None))
                self.assertEqual(dict(intended.sidecar)[xmp.CREATED], datetime.fromtimestamp(found.taken_utc, UTC).strftime("%Y:%m:%d %H:%M:%S+00:00"))
                self.assertEqual(managed_metadata.intended_of(managed_metadata.snapshot(intended)), intended)

    def test_a_hold_for_a_file_with_no_clock_says_so_and_never_puts_googles_instant_in_the_clock(self):
        for name, tags, found in NO_CLOCK_UNUSABLE_GOOGLE:
            with self.subTest(name):
                intended, facts = facts_of(tags, found, "IMAGE", True)
                self.assertEqual((intended.hold, intended.taken_from, intended.offset, intended.taken_utc), (HELD, None, None, None))
                parsed = json.loads(facts)
                self.assertEqual((parsed["wall_clock"], parsed["file_utc"], parsed["place_known"]), (None, None, False))
                self.assertFalse(offset_release.derivable(facts))
                self.assertFalse(offset_release.google_derivable(facts, managed_metadata.snapshot(intended), utc("2030-01-01T00:00:00")))

    def test_a_clock_of_any_kind_keeps_googles_instant_from_being_taken_without_the_owner(self):
        for name, tags in (("a wall clock", {"ExifIFD:DateTimeOriginal": CLOCK}), ("a wall clock with an offset", {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET),
                           ("a QuickTime UTC date", {"QuickTime:CreateDate": CLOCK})):
            with self.subTest(name):
                intended = intend(tags, google("2016-04-26T17:01:08"), "VIDEO" if "QuickTime" in name else "IMAGE")
                self.assertNotEqual(intended.taken_from, "google")

    def test_only_a_single_photo_and_one_that_asks_for_it_takes_googles_instant(self):
        for role in ("live_still", "live_video"):
            with self.subTest(role):
                intended = intend({}, google(), "IMAGE" if role == "live_still" else "VIDEO", role)
                self.assertEqual((intended.hold, intended.taken_from), (HELD, None))
        intended = intend({}, google(), "IMAGE", google_clock=False)
        self.assertEqual((intended.hold, intended.taken_from), (HELD, None))

    def test_a_place_in_another_zone_at_googles_instant_keeps_the_photo_held_in_the_release(self):
        held = intend({}, google(None), "IMAGE")
        self.assertEqual(held.hold, "no_instant")
        facts = json.dumps({"wall_clock": None, "file_utc": None, "google_utc": utc(ROME_GOOGLE), "place_known": True})
        for place, expected in ((None, True), (ROME, False), (ACCRA, True)):
            with self.subTest(place=place):
                found = replace(intend({}, google(ROME_GOOGLE), "IMAGE"), latitude=None if place is None else place[0], longitude=None if place is None else place[1])
                self.assertEqual(offset_release.google_derivable(facts, managed_metadata.snapshot(found), utc("2030-01-01T00:00:00")), expected)

    def test_an_offset_the_owner_chose_decides_whatever_the_clock_and_googles_instant_say(self):
        clock = {"ExifIFD:CreateDate": CLOCK}
        for name, tags, found, expected in (
                ("agreeing with Google", clock, google(), (None, "owner", -300)),
                ("not agreeing with Google", clock, google("2016-04-24T17:08:08"), (None, "owner", -300)),
                ("no Google instant", {"ExifIFD:DateTimeOriginal": CLOCK}, google(None), (None, "owner", -300)),
                ("a place in another zone", {"ExifIFD:DateTimeOriginal": CLOCK}, google(ROME_GOOGLE, ROME), (HELD, None, None))):
            with self.subTest(name):
                intended = intend(tags, found, "IMAGE", owner=OwnerValues(offset=-300))
                self.assertEqual((intended.hold, intended.taken_from, intended.offset), expected)

    def test_using_googles_time_decides_the_instant_as_utc_for_every_held_row_with_a_google_instant_and_never_from_the_clock(self):
        for name, tags, found, kind, corrects, hold, *_ in ROWS:
            if hold != HELD or found.taken_utc is None:
                continue
            with self.subTest(name):
                intended = intend(tags, found, kind, corrects=corrects, owner=OwnerValues(offset=0, instant=found.taken_utc))
                self.assertEqual((intended.hold, intended.taken_from, intended.offset, intended.taken_utc), (None, "owner", 0, found.taken_utc))
                self.assertTrue(dict(intended.sidecar)[xmp.CREATED].endswith("+00:00"))
                self.assertEqual(managed_metadata.taken_text(intended), datetime.fromtimestamp(found.taken_utc, UTC).isoformat())

    def test_using_googles_time_is_held_again_when_the_place_is_in_another_zone_at_that_instant(self):
        intended = intend({"ExifIFD:DateTimeOriginal": CLOCK}, google(ROME_GOOGLE, ROME), "IMAGE", owner=OwnerValues(offset=0, instant=utc(ROME_GOOGLE)))
        self.assertEqual((intended.hold, intended.taken_utc), (HELD, None))

    def test_googles_time_is_offered_for_exactly_the_held_rows_whose_facts_have_a_google_instant_and_no_agreeing_clock(self):
        for name, tags, found, kind, corrects, hold, *_ in ROWS:
            if hold != HELD:
                continue
            with self.subTest(name):
                _, facts = facts_of(tags, found, kind, corrects)
                parsed = json.loads(facts)
                expected = found.taken_utc is not None and ((parsed["wall_clock"] is None and parsed["file_utc"] is None)
                                                             or (parsed["wall_clock"] is not None and ingest_metadata.zone_offset(parsed["wall_clock"], datetime.fromtimestamp(found.taken_utc, UTC), 5.0) is None)
                                                             or (parsed["file_utc"] is not None and abs(parsed["file_utc"] - found.taken_utc) >= 5.0))
                self.assertEqual(holds.offers_google_time(parsed, found.taken_utc or 0.0), expected)
                self.assertEqual("use_google" in holds.allowed("unknown_offset", parsed, utc("2030-01-01T00:00:00")), expected)
