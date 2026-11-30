import unittest
from datetime import UTC, datetime

from darkroom.domain import managed_metadata, xmp
from darkroom.domain.ingest import offset_release
from darkroom.domain.managed_metadata import OwnerValues, intend

ROME, ACCRA = (45.4340, 12.3388), (5.6037, -0.1870)
CLOCK = "2016:04:24 12:01:08"
GOOGLE = "2016-04-24T17:01:08"
ROME_GOOGLE = "2016-04-24T10:01:08"
PLACE = {"Composite:GPSLatitude": ROME[0], "Composite:GPSLongitude": ROME[1]}
OFFSET = {"ExifIFD:OffsetTimeOriginal": "-05:00"}
HELD, DERIVED, FILE, SIDECAR = "unknown_offset", "sidecar_offset", "media", "sidecar"
BORROWED, CREATE_WITH_OFFSET = "a sidecar borrowed from the still", "a CreateDate with the file's own offset"
BORROWED_VIDEO, MODIFY_ONLY, NO_DATE = "a video borrowing its still's sidecar", "only a ModifyDate", "no date at all, Google's instant"
RETRIED_AND_HELD_AGAIN = {BORROWED, BORROWED_VIDEO, CREATE_WITH_OFFSET, MODIFY_ONLY, NO_DATE}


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
    (MODIFY_ONLY, {"IFD0:ModifyDate": CLOCK}, google(), "IMAGE", True, HELD, None, None),
    (NO_DATE, {}, google(), "IMAGE", True, HELD, None, None),
    ("no date at all, no Google instant", {}, google(None), "IMAGE", True, "no_instant", None, None),
    ("a video with a QuickTime UTC date and no place", {"QuickTime:CreateDate": CLOCK}, google(), "VIDEO", True, HELD, None, None),
    ("a video with an EXIF-style CreateDate", {"ExifIFD:CreateDate": CLOCK}, google(), "VIDEO", True, None, DERIVED, -300),
    (BORROWED_VIDEO, {"ExifIFD:CreateDate": CLOCK}, google(), "VIDEO", False, HELD, None, None),
    ("a video with its own Apple date and offset", {"Keys:CreationDate": CLOCK + "-05:00"}, google(), "VIDEO", True, None, FILE, -300),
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
