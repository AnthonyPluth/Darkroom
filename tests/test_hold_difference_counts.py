import unittest

from darkroom.domain import diagnostics, exception_breakdowns, managed_metadata
from darkroom.storage.models import ManagedHoldResolution, ManagedImportReceipt


class HoldDifferenceBucketTests(unittest.TestCase):
    def test_time_gaps_fall_into_named_buckets(self):
        wanted = "2024-05-01T10:00:00+01:00"
        for seen, bucket in (("2024-05-01T10:00:30+01:00", "under_1_minute"), ("2024-05-01T10:30:00+01:00", "under_1_hour"),
                             ("2024-05-01T20:00:00+01:00", "under_1_day"), ("2024-05-03T10:00:00+01:00", "1_day_or_more"),
                             ("2024-05-01T09:00:00+00:00", "under_1_minute")):
            with self.subTest(seen):
                self.assertEqual(diagnostics.gap_bucket({"immich_taken": seen, "intended_taken": wanted}), bucket)

    def test_a_missing_or_unparsable_time_is_named_for_why(self):
        wanted = "2024-05-01T10:00:00+01:00"
        for facts, bucket in (({"intended_taken": wanted}, "none_in_immich"), ({"immich_taken": None, "intended_taken": wanted}, "none_in_immich"),
                              ({"immich_taken": wanted}, "none_intended"), ({"immich_taken": "bad", "intended_taken": wanted}, "unreadable"),
                              ({"immich_taken": "2024-05-01T10:00:00", "intended_taken": wanted}, "unreadable"), ({"immich_taken": 5, "intended_taken": wanted}, "unreadable")):
            with self.subTest(facts):
                self.assertEqual(diagnostics.gap_bucket(facts), bucket)

    def test_offset_shift_is_in_hours(self):
        for facts, bucket in (({"immich_offset": 0, "intended_offset": 60}, "-1_hours"), ({"immich_offset": 120, "intended_offset": 60}, "+1_hours"),
                              ({"immich_offset": 0, "intended_offset": -330}, "+5.5_hours"), ({"immich_offset": 60, "intended_offset": 60}, "+0_hours"),
                              ({"immich_offset": None, "intended_offset": 60}, "none_in_immich"), ({"intended_offset": 60}, "none_in_immich"),
                              ({"immich_offset": 60, "intended_offset": None}, "none_intended"), ({"immich_offset": True, "intended_offset": 60}, "unreadable"),
                              ({"immich_offset": 60.0, "intended_offset": 60}, "unreadable")):
            with self.subTest(facts):
                self.assertEqual(diagnostics.offset_bucket(facts), bucket)

    def test_only_the_known_differences_are_named(self):
        for differs, names in ((["place", "capture_time"], ["capture_time", "place"]), (["description", "a caption canary"], ["description", "other"]),
                               (["kind", "other_thing"], ["other"]), ([], []), ("offset", []), (None, [])):
            with self.subTest(differs):
                self.assertEqual(diagnostics.difference_names({"differs": differs}), names)

    def test_what_darkroom_sent_is_read_as_whether_it_had_a_place_and_a_description(self):
        def intended(latitude, longitude, description):
            return managed_metadata.Intended("single", "IMAGE", 1.0, 0, "sidecar", latitude, longitude, None, description, None, (), None)
        for found, expected in ((intended(1.5, 2.5, "made up"), (True, True)), (intended(0.0, 0.0, None), (True, False)),
                                (intended(None, None, " \n "), (False, False)), (intended(None, None, "made up"), (False, True)), (None, (None, None))):
            with self.subTest(expected):
                self.assertEqual(diagnostics.sent_has(found), expected)


class ExceptionBreakdownBucketTests(unittest.TestCase):
    def test_googles_time_is_named_by_the_automatic_release_rule(self):
        now = 1_700_000_000.0
        for value, bucket in ((None, "none"), (0, "zero"), (0.0, "zero"), (-2_208_988_801.0, "before_1900"), (now + 2 * 86400, "in_the_future"),
                              (1_300_000_000, "usable"), (-2_208_988_800.0, "usable"), (now + 86400, "usable"), ("2011-03-13", "unreadable"), (True, "unreadable"),
                              (float("nan"), "unreadable"), ([1], "unreadable")):
            with self.subTest(value):
                self.assertEqual(exception_breakdowns.google_time(value, now), bucket)
                self.assertEqual(bucket == "usable", managed_metadata.automatic_google_instant(value, now) is not None)

    def test_what_immich_said_about_an_unusable_copy_is_a_fixed_name(self):
        for raw, bucket in ((None, "none_recorded"), ("{}", "none_recorded"), ('{"kind": null}', "none_recorded"), ("not json", "unreadable"), ("[]", "unreadable"),
                            ('{"kind": "external"}', "external"), ('{"kind": "a made-up canary"}', "other"), ('{"kind": 3}', "other")):
            with self.subTest(raw):
                self.assertEqual(exception_breakdowns.custody_of(raw), bucket)

    def test_a_not_settled_hold_with_no_difference_says_what_was_stored(self):
        for raw, bucket in ((None, "none_stored"), ("nope", "unreadable"), ('"text"', "unreadable"), ("{}", "no_differs"), ('{"differs": []}', "empty_differs"),
                            ('{"differs": "place"}', "unreadable"), ('{"differs": null}', "unreadable")):
            with self.subTest(raw):
                self.assertEqual(exception_breakdowns.unrecorded_facts(raw), bucket)

    def test_a_decisions_result_is_a_fixed_name(self):
        def decision(result):
            return ManagedHoldResolution(receipt_id=1, hold="unusable", action="recheck", decided_at=1.0, state="superseded", result=result)
        for row, bucket in ((None, None), (decision(None), None), (decision("still_unusable"), "still_unusable"), (decision("rehold:declined"), "rehold"),
                            (decision("something new"), "other")):
            with self.subTest(bucket):
                self.assertEqual(exception_breakdowns.result_of(row), bucket)

    def test_the_path_that_wrote_a_conflict_is_read_from_its_receipts_key(self):
        def receipt(key):
            return ManagedImportReceipt(resource_key=key, compound_key=key)
        for found, bucket in ((None, "no_receipt"), (receipt("backfill:media-item:7"), "copied_pair"), (receipt("media-item:7"), "pair_preflight"),
                              (receipt("takeout-entry:7"), "other")):
            with self.subTest(bucket):
                self.assertEqual(exception_breakdowns.written_by(found), bucket)
