import unittest

from darkroom.domain import diagnostics, managed_metadata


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
