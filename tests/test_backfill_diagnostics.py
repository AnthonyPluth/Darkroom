import unittest
from unittest import mock

from darkroom.domain import backfill_diagnostics as diag
from darkroom.providers import immich
from tests.fakes.immich import FakeImmich, FakePerson
from tests.privacy import no_leaks

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
PERSON_KEY = "diagnostics-person-key-canary"
OTHER_KEY = "diagnostics-other-key-canary"
ADMIN_KEY = "diagnostics-admin-key-canary"
MIB = 1 << 20


def reader_of(found=None, error=None):
    reader = mock.Mock(spec=immich.ManagedReader)
    reader.account.side_effect = error
    reader.account.return_value = found
    return reader


class KindTests(unittest.TestCase):
    def test_each_suffix_lands_in_a_fixed_class_and_anything_else_is_other(self):
        cases = {"a/IMG_1.JPG": "photo_jpeg", "b.heic": "photo_heic", "c.dng": "photo_raw", "d.MP4": "video_mp4", "e.mov": "video_mov", "f.MP": "video_mp",
                 "g.mv": "video_mv", "h.3g2": "video_3g2", "i.3gp": "video_3gp", "j.xyz": "other", "no-suffix": "other", "k.tar.gz": "other"}
        for name, kind in cases.items():
            with self.subTest(name=name):
                self.assertEqual(diag.kind_of(name), kind)

    def test_sizes_and_ages_fall_into_fixed_buckets_at_their_edges(self):
        sizes = {-1: "empty", 0: "empty", 1: "under_1mib", MIB - 1: "under_1mib", MIB: "under_10mib", 100 * MIB: "under_1gib",
                 4096 * MIB - 1: "under_4gib", 4096 * MIB: "4gib_or_more"}
        for count, bucket in sizes.items():
            with self.subTest(count=count):
                self.assertEqual(diag.size_of(count), bucket)
        ages = {0.0: "under_1h", 3599.0: "under_1h", 3600.0: "under_6h", 23 * 3600.0: "under_1d", 2 * 86400.0: "under_3d", 5 * 86400.0: "under_7d",
                7 * 86400.0: "7d_or_more"}
        for seconds, bucket in ages.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(diag.age_of(seconds), bucket)

    def test_the_breakdowns_count_by_cause_and_never_name_a_file(self):
        found = {1: diag.stalled("refused_http_400_unsupported_type", "x/CANARY_NAME_0001.MP", 3 * MIB),
                 2: diag.stalled("refused_http_400_unsupported_type", "x/CANARY_NAME_0002.mv", 5),
                 3: diag.stalled("refused_http_400_quota", "x/CANARY_NAME_0003.jpg", 2 * MIB), 4: diag.stalled("waiting", "x/CANARY_NAME_0004.png", 0)}
        logged = [diag.by_kind(found), diag.by_size(found), diag.bytes_by_cause(found)]
        self.assertEqual(logged[0], {"refused_http_400_quota__photo_jpeg": 1, "refused_http_400_unsupported_type__video_mp": 1,
                                     "refused_http_400_unsupported_type__video_mv": 1, "waiting__photo_png": 1})
        self.assertEqual(logged[1], {"refused_http_400_quota__under_10mib": 1, "refused_http_400_unsupported_type__under_10mib": 1,
                                     "refused_http_400_unsupported_type__under_1mib": 1, "waiting__empty": 1})
        self.assertEqual(logged[2], {"refused_http_400_quota": 2 * MIB, "refused_http_400_unsupported_type": 3 * MIB + 5, "waiting": 0})
        self.assertNotIn("CANARY", repr(logged))


class AccountFieldTests(unittest.TestCase):
    def test_a_limited_quota_says_how_much_is_free_and_whether_it_is_full(self):
        fields = diag.account_fields(reader_of(immich.Account("v1.135.3", 10 * MIB, 10 * MIB)), 4 * MIB)
        self.assertEqual(fields, {"read": "ok", "version": "v1.135.3", "pending_bytes": 4 * MIB, "used_bytes": 10 * MIB, "quota": "limited",
                                  "quota_bytes": 10 * MIB, "free_bytes": 0, "over_quota": True})

    def test_no_quota_is_unlimited_and_a_missing_one_is_not_reported(self):
        self.assertEqual(diag.account_fields(reader_of(immich.Account("2.0.1", None, 7)), 0),
                         {"read": "ok", "version": "2.0.1", "pending_bytes": 0, "used_bytes": 7, "quota": "unlimited"})
        self.assertEqual(diag.account_fields(reader_of(immich.Account(None, immich.QUOTA_ABSENT, None)), 0),
                         {"read": "ok", "version": "unknown", "pending_bytes": 0, "quota": "not_reported"})
        self.assertEqual(diag.account_fields(reader_of(immich.Account("v1.1.1", 5, None)), 0),
                         {"read": "ok", "version": "v1.1.1", "pending_bytes": 0, "quota": "limited", "quota_bytes": 5})

    def test_a_version_that_is_not_a_plain_number_is_unknown(self):
        for given in ("v1.2.3 secret-canary", "../etc", "", "1.2"):
            with self.subTest(given=given):
                self.assertEqual(diag.version_of(given), "unknown")

    def test_a_failed_read_is_a_fixed_class(self):
        cases = ((immich.NotOwner("x"), "not_owner"), (immich.ImmichFailed("x", 403), "failed_http_403"), (immich.Unavailable("x", 503), "failed_http_503"),
                 (immich.Unavailable("x"), "unreachable"), (immich.ImmichFailed("x"), "failed"), (immich.ImmichFailed("x", True), "failed"))
        for error, read in cases:
            with self.subTest(read=read):
                self.assertEqual(diag.account_fields(reader_of(error=error), 9), {"read": read})


class AccountReadTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", PERSON_KEY), FakePerson("sam", OTHER, "lib-sam", OTHER_KEY)], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.version = "v1.135.3"
        self.client = immich.Client(self.fake.url, ADMIN_KEY, timeout=5)

    def test_it_reads_the_persons_quota_usage_and_the_server_version_with_two_gets(self):
        self.fake.state.quotas[OWNER] = 1000
        with no_leaks(self, PERSON_KEY, ADMIN_KEY):
            found = immich.ManagedReader(self.client, PERSON_KEY, OWNER, access="import").account()
        self.assertEqual(found, immich.Account("v1.135.3", 1000, 0))
        self.assertEqual(self.fake.requests(), [("GET", "/api/users/me"), ("GET", "/api/server/about")])

    def test_no_quota_is_none(self):
        self.assertEqual(immich.ManagedReader(self.client, PERSON_KEY, OWNER).account().quota_bytes, None)

    def test_a_key_of_another_person_is_refused_before_anything_else_is_read(self):
        with self.assertRaises(immich.NotOwner):
            immich.ManagedReader(self.client, OTHER_KEY, OWNER).account()
        self.assertEqual(self.fake.requests(), [("GET", "/api/users/me")])

    def test_odd_answers_are_not_reported_rather_than_trusted(self):
        identity = {"id": OWNER, "quotaSizeInBytes": -5, "quotaUsageInBytes": "lots"}
        with mock.patch.object(immich.Client, "call", side_effect=[identity, ["not", "a", "dict"]]):
            found = immich.ManagedReader(self.client, PERSON_KEY, OWNER).account()
        self.assertEqual(found, immich.Account(None, immich.QUOTA_ABSENT, None))
        with mock.patch.object(immich.Client, "call", side_effect=[{"id": OWNER}, {"version": "v2.0.0"}]):
            self.assertEqual(immich.ManagedReader(self.client, PERSON_KEY, OWNER).account(), immich.Account("v2.0.0", immich.QUOTA_ABSENT, None))


if __name__ == "__main__":
    unittest.main()
