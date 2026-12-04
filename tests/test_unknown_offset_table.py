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


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def google(text=GOOGLE, place=None):
    return xmp.GoogleMetadata(*(place or (None, None)), None if text is None else utc(text), None)


ROWS = [
    ("DateTimeOriginal, Google a whole zone away", {"ExifIFD:DateTimeOriginal": CLOCK}, google(), "IMAGE", True, None, DERIVED, -300),
    ("CreateDate only (what an editor writes), Google a whole zone away", {"ExifIFD:CreateDate": CLOCK}, google(), "IMAGE", True, None, DERIVED, -300),
    ("CreateDate only with a SubSecTime", {"ExifIFD:CreateDate": CLOCK, "ExifIFD:SubSecTimeOriginal": "254"}, google(), "IMAGE", True, None, DERIVED, -300),
    ("CreateDate only, Google a day and more away (a scan date)", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-26T17:01:08"), "IMAGE", True, None, AUTOMATIC, 0),
    ("CreateDate only, not a quarter hour apart", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:08:08"), "IMAGE", True, None, AUTOMATIC, 0),
    ("CreateDate only, a few seconds off", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:01:30"), "IMAGE", True, None, AUTOMATIC, 0),
    ("CreateDate only, four seconds off a whole zone", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:01:12"), "IMAGE", True, None, DERIVED, -300),
    ("CreateDate only, five seconds off a whole zone", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:01:13"), "IMAGE", True, None, AUTOMATIC, 0),
    ("CreateDate only, no Google instant", {"ExifIFD:CreateDate": CLOCK}, google(None), "IMAGE", True, HELD, None, None),
    (BORROWED, {"ExifIFD:CreateDate": CLOCK}, google(), "IMAGE", False, None, AUTOMATIC, -300),
    (CREATE_WITH_OFFSET, {"ExifIFD:CreateDate": CLOCK} | OFFSET, google(), "IMAGE", True, None, AUTOMATIC, -300),
    ("CreateDate only, the file's own place agrees", {"ExifIFD:CreateDate": CLOCK} | PLACE, google(ROME_GOOGLE), "IMAGE", True, None, SIDECAR, 120),
    ("CreateDate only, Google's place agrees", {"ExifIFD:CreateDate": CLOCK}, google(ROME_GOOGLE, ROME), "IMAGE", True, None, SIDECAR, 120),
    ("CreateDate only, Google's place in another zone", {"ExifIFD:CreateDate": CLOCK}, google(ROME_GOOGLE, ACCRA), "IMAGE", True, None, SIDECAR, 0),
    ("DateTimeOriginal, Google's place agrees", {"ExifIFD:DateTimeOriginal": CLOCK}, google(ROME_GOOGLE, ROME), "IMAGE", True, None, DERIVED, 120),
    ("DateTimeOriginal, Google's place in another zone", {"ExifIFD:DateTimeOriginal": CLOCK}, google(ROME_GOOGLE, ACCRA), "IMAGE", True, None, AUTOMATIC, 0),
    ("DateTimeOriginal, Google a day and more away", {"ExifIFD:DateTimeOriginal": CLOCK}, google("2016-04-26T17:01:08"), "IMAGE", True, None, AUTOMATIC, 0),
    ("DateTimeOriginal with the file's own offset", {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET, google(), "IMAGE", True, None, FILE, -300),
    ("DateTimeOriginal with the file's own place", {"ExifIFD:DateTimeOriginal": CLOCK} | PLACE, google(ROME_GOOGLE), "IMAGE", True, None, FILE, 120),
    (MODIFY_ONLY, {"IFD0:ModifyDate": CLOCK}, google(), "IMAGE", True, None, AUTOMATIC, 0),
    (NO_DATE, {}, google(), "IMAGE", True, None, AUTOMATIC, 0),
    ("no date at all, no Google instant", {}, google(None), "IMAGE", True, "no_instant", None, None),
    ("a video with a QuickTime UTC date and no place", {"QuickTime:CreateDate": CLOCK}, google(), "VIDEO", True, None, AUTOMATIC, 0),
    ("a video whose QuickTime UTC date is Google's instant", {"QuickTime:CreateDate": UTC_CLOCK}, google(), "VIDEO", True, None, AUTOMATIC, 0),
    ("a video whose QuickTime UTC date is two seconds from Google's", {"QuickTime:CreateDate": UTC_CLOCK}, google("2016-04-24T17:01:10"), "VIDEO", True, None, AUTOMATIC, 0),
    ("a video whose QuickTime UTC date is four seconds before Google's", {"QuickTime:CreateDate": UTC_CLOCK}, google("2016-04-24T17:01:04"), "VIDEO", True, None, AUTOMATIC, 0),
    ("a video whose QuickTime UTC date is five seconds from Google's", {"QuickTime:CreateDate": UTC_CLOCK}, google("2016-04-24T17:01:13"), "VIDEO", True, None, AUTOMATIC, 0),
    ("a video whose QuickTime UTC date is Google's instant, Google's place in another zone", {"QuickTime:CreateDate": "2016:04:24 10:01:08"}, google(ROME_GOOGLE, ROME), "VIDEO", True, None, FILE, 120),
    ("a video with an EXIF-style CreateDate", {"ExifIFD:CreateDate": CLOCK}, google(), "VIDEO", True, None, DERIVED, -300),
    (BORROWED_VIDEO, {"ExifIFD:CreateDate": CLOCK}, google(), "VIDEO", False, None, AUTOMATIC, -300),
    ("a video with its own Apple date and offset", {"Keys:CreationDate": CLOCK + "-05:00"}, google(), "VIDEO", True, None, FILE, -300),
    ("DateTimeOriginal with the file's own offset, Google an hour away", {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET, google("2016-04-24T16:01:08"), "IMAGE", True, None, AUTOMATIC, -300),
    ("DateTimeOriginal with the file's own offset, Google six seconds away", {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET, google("2016-04-24T17:01:14"), "IMAGE", True, None, AUTOMATIC, -300),
    ("DateTimeOriginal with the file's own offset, Google four seconds away", {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET, google("2016-04-24T17:01:12"), "IMAGE", True, None, FILE, -300),
    ("DateTimeOriginal with the file's own offset, a borrowed sidecar an hour away", {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET, google("2016-04-24T16:01:08"), "IMAGE", False, None, FILE, -300),
    ("DateTimeOriginal with the file's own place, Google an hour away", {"ExifIFD:DateTimeOriginal": CLOCK} | PLACE, google("2016-04-24T11:01:08"), "IMAGE", True, None, AUTOMATIC, 120),
]
HAND_SET = [
    ("a wall clock a day and more from Google", {"ExifIFD:DateTimeOriginal": CLOCK}, google("2016-04-26T17:01:08"), "IMAGE"),
    ("a wall clock not a quarter hour from Google", {"ExifIFD:CreateDate": CLOCK}, google("2016-04-24T17:08:08"), "IMAGE"),
    ("a QuickTime UTC date hours from Google", {"QuickTime:CreateDate": CLOCK}, google(), "VIDEO"),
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

    def test_no_photo_with_a_usable_google_instant_is_held_and_each_takes_exactly_googles_instant_unless_its_own_agrees(self):
        for name, tags, found, kind, corrects, _hold, source, _offset in ROWS:
            with self.subTest(name):
                intended, facts = facts_of(tags, found, kind, corrects)
                usable = found.taken_utc is not None and found.taken_utc < utc("2100-01-01T00:00:00")
                self.assertEqual(intended.hold is None, usable or source == FILE)
                self.assertEqual(facts is None, intended.hold is None)
                if source == AUTOMATIC:
                    self.assertEqual(intended.taken_utc, found.taken_utc)
                    self.assertEqual(managed_metadata.instant_of(managed_metadata.taken_text(intended)), found.taken_utc)
                    self.assertEqual(managed_metadata.intended_of(managed_metadata.snapshot(intended)), intended)
                elif usable and corrects:
                    self.assertLess(abs(intended.taken_utc - found.taken_utc), 5.0)

    def test_a_file_with_no_clock_and_a_google_instant_that_is_usable_takes_it_as_utc_and_is_never_held(self):
        for name, tags, found, kind, corrects, *_, source, _offset in ROWS:
            if source != AUTOMATIC or not (name in (MODIFY_ONLY, NO_DATE) or "is Google's instant" in name or "seconds from Google's" in name or "seconds before Google's" in name):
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

    def test_a_clock_of_any_kind_that_disagrees_with_googles_instant_gives_way_to_it_without_the_owner(self):
        for name, tags, expected in (("a wall clock", {"ExifIFD:DateTimeOriginal": CLOCK}, 0), ("a wall clock with an offset", {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET, -300),
                                     ("a QuickTime UTC date", {"QuickTime:CreateDate": CLOCK}, 0)):
            with self.subTest(name):
                found = google("2016-04-26T17:01:08")
                intended = intend(tags, found, "VIDEO" if "QuickTime" in name else "IMAGE")
                self.assertEqual((intended.hold, intended.taken_from, intended.taken_utc, intended.offset), (None, "google" if expected == 0 else "sidecar", found.taken_utc, expected))

    def test_a_clock_never_gives_way_to_a_google_instant_that_is_missing_or_unusable_or_to_a_transfer(self):
        clock = {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET
        own = utc("2016-04-24T17:01:08")
        intended = intend(clock, google(None), "IMAGE")
        self.assertEqual((intended.hold, intended.taken_from, intended.taken_utc, intended.offset), (None, "media", own, -300))
        for name, found in (("zero", xmp.GoogleMetadata(None, None, 0.0, None)), ("before 1900", google("1850-04-24T17:01:08")), ("far ahead", google("2999-04-24T17:01:08"))):
            with self.subTest(name):
                intended = intend({"ExifIFD:CreateDate": CLOCK}, found, "IMAGE")
                self.assertEqual((intended.hold, intended.taken_from, intended.taken_utc), (HELD, None, None))
        for name, options in (("a transfer", {"google_clock": False}), ("an owner's offset", {"owner": OwnerValues(offset=-300)})):
            with self.subTest(name):
                intended = intend(clock, google("2016-04-24T16:01:08"), "IMAGE", **options)
                self.assertEqual((intended.taken_utc, intended.offset), (own, -300))
                self.assertNotEqual(intended.taken_from, "google")

    def test_a_live_photo_half_takes_googles_instant_like_a_single_and_a_transfer_never_does(self):
        clock = {"ExifIFD:DateTimeOriginal": CLOCK} | OFFSET
        for role in ("live_still", "live_video"):
            with self.subTest(role):
                kind = "IMAGE" if role == "live_still" else "VIDEO"
                single, half = intend({}, google(), kind), intend({}, google(), kind, role)
                self.assertEqual((half.hold, half.taken_from, half.taken_utc, half.offset, half.role), (None, "google", single.taken_utc, single.offset, role))
                corrected = intend(clock, google("2016-04-24T16:01:08"), kind, role)
                self.assertEqual((corrected.hold, corrected.taken_from, corrected.taken_utc), (None, "google", utc("2016-04-24T16:01:08")))
                borrowed = intend(clock, google("2016-04-24T16:01:08"), kind, role, corrects=False)
                self.assertEqual((borrowed.taken_from, borrowed.taken_utc), ("media", utc("2016-04-24T17:01:08")))
                for name, found in (("zero", xmp.GoogleMetadata(None, None, 0.0, None)), ("far ahead", google("2999-04-24T17:01:08"))):
                    self.assertEqual(intend({"ExifIFD:CreateDate": CLOCK}, found, kind, role).hold, HELD, name)
        intended = intend({}, google(), "IMAGE", google_clock=False)
        self.assertEqual((intended.hold, intended.taken_from), (HELD, None))

    def test_a_place_at_googles_instant_gives_the_offset_and_never_keeps_the_photo_held(self):
        for place, offset in ((ROME, 120), (ACCRA, 0)):
            with self.subTest(place=place):
                for tags, found in (({}, google("2016-04-26T17:01:08", place)), ({"ExifIFD:DateTimeOriginal": CLOCK}, google("2016-04-24T17:08:08", place))):
                    intended = intend(tags, found, "IMAGE")
                    self.assertEqual((intended.hold, intended.taken_utc, intended.offset), (None, found.taken_utc, offset))
                    self.assertEqual(intended.taken_from, "google" if tags else "sidecar")
        facts = json.dumps({"wall_clock": None, "file_utc": None, "google_utc": utc(ROME_GOOGLE), "place_known": True})
        for place in (None, ROME, ACCRA):
            with self.subTest(release=place):
                found = replace(intend({}, google(None), "IMAGE"), hold=HELD, latitude=None if place is None else place[0], longitude=None if place is None else place[1])
                self.assertTrue(offset_release.google_derivable(facts, managed_metadata.snapshot(found), utc("2030-01-01T00:00:00")))

    def test_the_release_tries_every_single_photo_held_with_a_usable_google_instant_and_no_other(self):
        held = managed_metadata.snapshot(replace(intend({}, google(None), "IMAGE"), hold=HELD))
        half = managed_metadata.snapshot(replace(intend({}, google(None), "IMAGE", "live_still"), hold=HELD))
        now = utc("2030-01-01T00:00:00")
        for name, facts, snapshot, expected in (
                ("a clock that disagrees", {"wall_clock": "2016-04-24T12:01:08", "file_utc": None, "google_utc": utc("2016-04-26T17:01:08"), "place_known": False}, held, True),
                ("a QuickTime instant that disagrees", {"wall_clock": None, "file_utc": utc(GOOGLE), "google_utc": utc("2016-04-26T17:01:08"), "place_known": True}, held, True),
                ("no Google instant", {"wall_clock": "2016-04-24T12:01:08", "file_utc": None, "google_utc": None, "place_known": False}, held, False),
                ("a Google instant of zero", {"wall_clock": None, "file_utc": None, "google_utc": 0.0, "place_known": False}, held, False),
                ("a Google instant far ahead", {"wall_clock": None, "file_utc": None, "google_utc": utc("2999-04-24T17:01:08"), "place_known": False}, held, False),
                ("a Live Photo half", {"wall_clock": "2016-04-24T12:01:08", "file_utc": None, "google_utc": utc("2016-04-26T17:01:08"), "place_known": False}, half, False)):
            with self.subTest(name):
                self.assertEqual(offset_release.google_derivable(json.dumps(facts), snapshot, now), expected)

    def test_a_file_whose_own_time_is_a_utc_instant_is_never_held_for_want_of_a_zone_and_is_sent_at_that_instant_at_utc(self):
        own = utc(GOOGLE)
        for name, tags, found, corrects in (
                ("no Google instant", {"QuickTime:CreateDate": UTC_CLOCK}, google(None), True),
                ("a Google instant of zero", {"QuickTime:CreateDate": UTC_CLOCK}, xmp.GoogleMetadata(None, None, 0.0, None), True),
                ("a Google instant far ahead", {"QuickTime:CreateDate": UTC_CLOCK}, google("2999-04-24T17:01:08"), True),
                ("a Google instant before 1900", {"QuickTime:CreateDate": UTC_CLOCK}, google("1850-04-24T17:01:08"), True),
                ("a Track date only", {"Track1:CreateDate": UTC_CLOCK}, google(None), True)):
            with self.subTest(name):
                intended, facts = facts_of(tags, found, "VIDEO", corrects)
                self.assertEqual((intended.hold, intended.taken_from, intended.taken_utc, intended.offset, facts), (None, "file_utc", own, 0, None))
                self.assertEqual(dict(intended.sidecar)[xmp.CREATED], "2016:04:24 17:01:08+00:00")
                self.assertIn(b'exif:DateTimeOriginal="2016-04-24T17:01:08+00:00"', xmp.upload_sidecar(dict(intended.sidecar)))
                self.assertEqual(managed_metadata.taken_text(intended), "2016-04-24T17:01:08+00:00")
                self.assertEqual(managed_metadata.intended_of(managed_metadata.snapshot(intended)), intended)
                half = intend(tags, found, "VIDEO", "live_video", corrects)
                self.assertEqual((half.hold, half.taken_from, half.offset), (None, "file_utc", 0))

    def test_a_utc_instant_at_a_place_in_a_known_zone_and_a_usable_google_time_keep_their_rules(self):
        placed = intend({"QuickTime:CreateDate": "2016:04:24 10:01:08"} | PLACE, google(None), "VIDEO")
        self.assertEqual((placed.hold, placed.taken_from, placed.offset, xmp.CREATED in dict(placed.sidecar)), (None, FILE, 120, False))
        same = intend({"QuickTime:CreateDate": UTC_CLOCK}, google(), "VIDEO")
        self.assertEqual((same.taken_from, same.offset, same.taken_utc), (AUTOMATIC, 0, utc(GOOGLE)))
        apart = intend({"QuickTime:CreateDate": UTC_CLOCK}, google("2016-04-26T17:01:08"), "VIDEO")
        self.assertEqual((apart.taken_from, apart.offset, apart.taken_utc), (AUTOMATIC, 0, utc("2016-04-26T17:01:08")))

    def test_a_wall_clock_with_no_zone_and_a_file_with_no_clock_stay_held_without_a_usable_google_instant(self):
        for name, tags, found, hold in (
                ("a wall clock, no place, no Google instant", {"ExifIFD:DateTimeOriginal": CLOCK}, google(None), HELD),
                ("a CreateDate, no place, no Google instant", {"ExifIFD:CreateDate": CLOCK}, google(None), HELD),
                ("a wall clock, no place, a Google instant of zero", {"ExifIFD:DateTimeOriginal": CLOCK}, xmp.GoogleMetadata(None, None, 0.0, None), HELD),
                ("a video's wall clock, no place, no Google instant", {"ExifIFD:CreateDate": CLOCK}, google(None), HELD),
                ("no clock, no Google instant", {}, google(None), "no_instant"),
                ("a video with no clock, no Google instant", {}, google(None), "no_instant")):
            with self.subTest(name):
                intended = intend(tags, found, "VIDEO" if "video" in name else "IMAGE")
                self.assertEqual((intended.hold, intended.taken_utc, intended.offset), (hold, None, None))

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
        for name, tags, found, kind in HAND_SET:
            corrects = True
            with self.subTest(name):
                intended = intend(tags, found, kind, corrects=corrects, owner=OwnerValues(offset=0, instant=found.taken_utc))
                self.assertEqual((intended.hold, intended.taken_from, intended.offset, intended.taken_utc), (None, "owner", 0, found.taken_utc))
                self.assertTrue(dict(intended.sidecar)[xmp.CREATED].endswith("+00:00"))
                self.assertEqual(managed_metadata.taken_text(intended), datetime.fromtimestamp(found.taken_utc, UTC).isoformat())

    def test_using_googles_time_is_held_again_when_the_place_is_in_another_zone_at_that_instant(self):
        intended = intend({"ExifIFD:DateTimeOriginal": CLOCK}, google(ROME_GOOGLE, ROME), "IMAGE", owner=OwnerValues(offset=0, instant=utc(ROME_GOOGLE)))
        self.assertEqual((intended.hold, intended.taken_utc), (HELD, None))

    def test_googles_time_is_offered_for_exactly_the_held_facts_that_have_a_google_instant_and_no_agreeing_clock(self):
        for name, tags, found, kind in (*HAND_SET, ("a wall clock that agrees", {"ExifIFD:CreateDate": CLOCK}, google(), "IMAGE"),
                                        ("a wall clock and no Google instant", {"ExifIFD:CreateDate": CLOCK}, google(None), "IMAGE"), ("no clock", {}, google(), "IMAGE")):
            with self.subTest(name):
                intended = replace(intend(tags, google(None), kind), hold=HELD)
                parsed = json.loads(managed_metadata.held_facts(tags, found, intended))
                expected = found.taken_utc is not None and ((parsed["wall_clock"] is None and parsed["file_utc"] is None)
                                                             or (parsed["wall_clock"] is not None and ingest_metadata.zone_offset(parsed["wall_clock"], datetime.fromtimestamp(found.taken_utc, UTC), 5.0) is None)
                                                             or (parsed["file_utc"] is not None and abs(parsed["file_utc"] - found.taken_utc) >= 5.0))
                self.assertEqual(expected, "agrees" not in name and "no Google" not in name)
                self.assertEqual(holds.offers_google_time(parsed, found.taken_utc or 0.0), expected)
                self.assertEqual("use_google" in holds.allowed("unknown_offset", parsed, utc("2030-01-01T00:00:00")), expected)
