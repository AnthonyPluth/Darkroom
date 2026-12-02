import ast
import dataclasses
import hashlib
import io
import time
import unittest
from pathlib import Path
from unittest import mock

from darkroom import tls
from darkroom.providers import immich
from darkroom.server import jobs
from darkroom.storage import secretbox
from darkroom.storage.models import Person
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
from tests.shared import settings_from

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
ASSET = "33333333-3333-4333-8333-333333333333"
SECOND = "44444444-4444-4444-8444-444444444444"
KEY = "access-once-person-key-canary"
OTHER_KEY = "access-once-other-key-canary"
ADMIN_KEY = "access-once-admin-key-canary"
SECRET = "access-once-secret"
DATA = b"generated access once bytes"
SHA1 = hashlib.sha1(DATA, usedforsecurity=False).hexdigest()
TAKEN = "2024-01-02T03:04:05+00:00"
READ = frozenset({"user.read", "server.about", "asset.read", "asset.download"})
IMPORT = READ | {"asset.upload"}
ME = ("GET", "/api/users/me")
KEYS = ("GET", "/api/api-keys/me")
ASSET_READ = ("GET", f"/api/assets/{ASSET}")
READ_REFUSAL = "managed Immich reads require only the approved read permissions"


def upload_body():
    return immich.MultipartUpload(immich.UploadSource(io.BytesIO(DATA), len(DATA), SHA1), "generated.jpg", TAKEN, TAKEN)


class World(unittest.TestCase):
    def setUp(self):
        self.person = FakePerson("jo", OWNER, "lib-jo", KEY)
        self.fake = FakeImmich([self.person], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.permissions = tuple(sorted(READ))
        self.fake.add_asset(FakeAsset(ASSET, OWNER, DATA))
        self.fake.add_asset(FakeAsset(SECOND, OWNER, DATA + b"2"))
        self.client = immich.Client(self.fake.url, ADMIN_KEY, timeout=3)

    def reader(self, access="read", key=KEY, owner=OWNER, passes=None):
        extra = {} if passes is None else {"passes": passes}
        return immich.ManagedReader(self.client, key, owner, access=access, **extra)

    def seen(self, request):
        return self.fake.requests().count(request)

    def checks(self):
        return self.seen(ME), self.seen(KEYS)


EVERY_METHOD = {
    "custody": lambda reader: reader.custody(ASSET),
    "custody_all": lambda reader: reader.custody_all([ASSET]),
    "_read_custody": lambda reader: reader._read_custody(ASSET),
    "get_asset": lambda reader: reader.get_asset(ASSET),
    "extracted": lambda reader: reader.extracted(ASSET),
    "can_trash": lambda reader: reader.can_trash(),
    "transfer_trash": lambda reader: reader.transfer_trash(ASSET),
    "is_in_trash": lambda reader: reader.is_in_trash(ASSET),
    "unless_trashed": lambda reader: reader.unless_trashed(ASSET),
    "upload": lambda reader: reader.upload(upload_body(), lambda: None),
    "bulk_check": lambda reader: reader.bulk_check(SHA1),
    "managed_with_checksum": lambda reader: reader.managed_with_checksum(SHA1),
    "taken_near": lambda reader: reader.taken_near(1_700_000_000.0, 1.0),
    "camera_names": lambda reader: reader.camera_names(None, False),
    "camera_count": lambda reader: reader.camera_count(immich.CameraSearch()),
    "camera_random": lambda reader: reader.camera_random(immich.CameraSearch(), 5),
    "camera_shared": lambda reader: reader.camera_shared(immich.CameraSearch(), 5),
    "camera_page": lambda reader: reader.camera_page(immich.CameraSearch(), 1, 5, True),
    "verify_original": lambda reader: reader.verify_original(ASSET, SHA1, len(DATA)),
    "verify_stored": lambda reader: reader.verify_stored(ASSET, SHA1, len(DATA)),
    "stored_copy": lambda reader: reader.stored_copy(ASSET, SHA1, len(DATA)),
    "original_chunks": lambda reader: list(reader.original_chunks(ASSET, SHA1)),
    "is_administrator": lambda reader: reader.is_administrator(),
}
EVERY_EXCEPTION = (immich.ImmichFailed("failed"), immich.Unavailable("down"), immich.NotCustody("not custody", "other_bytes"), immich.NotVisible("hidden", 400),
                   immich.ChecksumMismatch("mismatch"), immich.SizeNotReported("no size"), immich.NotPermitted("no", 403), immich.NotMissing("present"),
                   immich.UploadUncertain("lost"), KeyError("key"), ValueError("value"), TypeError("type"), OSError("os"), RuntimeError("other"))
PROVIDER = Path(__file__).resolve().parent.parent / "darkroom" / "providers" / "immich.py"
NOT_CALLS = {"__post_init__", "identity", "guard", "check_access", "verify_access"}


class EveryMethodDropsThePassTests(World):
    def test_every_method_of_every_reader_is_wrapped_so_a_new_one_cannot_forget(self):
        tree = ast.parse(PROVIDER.read_text())
        for cls in (node for node in tree.body if isinstance(node, ast.ClassDef) and node.name in ("ManagedReader", "EnrichReader")):
            for method in (node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name not in NOT_CALLS):
                with self.subTest(method=f"{cls.name}.{method.name}"):
                    self.assertIn("guarded", [getattr(d, "id", None) for d in method.decorator_list])
        named = {node.name for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ManagedReader" for node in node.body
                 if isinstance(node, ast.FunctionDef) and node.name not in NOT_CALLS}
        self.assertEqual(named, set(EVERY_METHOD))

    def test_every_method_and_every_exception_from_its_end_drops_the_pass(self):
        for name, call in EVERY_METHOD.items():
            body = getattr(immich.ManagedReader, name).__wrapped__
            for failure in EVERY_EXCEPTION:
                with self.subTest(method=name, failure=type(failure).__name__):
                    self.setUp()
                    self.fake.state.permissions = tuple(sorted(IMPORT))
                    reader = self.reader("import")
                    reader.get_asset(ASSET)
                    self.assertEqual(self.checks(), (1, 1))

                    def ending(self, *args, body=body, failure=failure, **kwargs):
                        try:
                            result = body(self, *args, **kwargs)
                        except immich.NotPermitted:
                            result = None
                        if hasattr(result, "__next__"):
                            list(result)
                        raise failure
                    with mock.patch.object(immich.ManagedReader, name, immich.guarded(ending)), self.assertRaises(type(failure)):
                        call(reader)
                    self.fake.state.requests.clear()
                    self.assertEqual(reader.get_asset(SECOND).id, SECOND)
                    self.assertEqual(self.checks(), (1, 1))
                    self.fake.state.requests.clear()
                    with mock.patch.object(immich.ManagedReader, name, immich.guarded(ending)), self.assertRaises(type(failure)):
                        call(reader)
                    self.fake.state.permissions = (*sorted(IMPORT), "asset.update")
                    self.fake.state.requests.clear()
                    with self.assertRaisesRegex(immich.ImmichFailed, "approved import permissions"):
                        reader.get_asset(SECOND)
                    self.assertEqual(set(self.fake.requests()), {ME, KEYS})
                    self.fake.stop()

    def test_real_verification_failures_end_the_pass(self):
        cases = (lambda r: r.verify_original(ASSET, SHA1, len(DATA) + 1), lambda r: r.verify_original(ASSET, "a" * 40, len(DATA)),
                 lambda r: r.verify_stored(ASSET, SHA1, len(DATA) + 1), lambda r: r.verify_stored(ASSET, "a" * 40, len(DATA)))
        for call in cases:
            self.setUp()
            reader = self.reader()
            reader.get_asset(ASSET)
            with self.assertRaises(immich.ImmichFailed):
                call(reader)
            self.fake.state.permissions = (*sorted(READ), "asset.update")
            with self.assertRaisesRegex(immich.ImmichFailed, READ_REFUSAL):
                reader.get_asset(SECOND)
            self.fake.stop()
        self.setUp()
        self.fake.state.omit_size = True
        reader = self.reader()
        reader.get_asset(ASSET)
        with self.assertRaises(immich.SizeNotReported):
            reader.verify_stored(ASSET, SHA1, len(DATA))
        self.fake.state.permissions = (*sorted(READ), "asset.update")
        with self.assertRaisesRegex(immich.ImmichFailed, READ_REFUSAL):
            reader.get_asset(SECOND)


class OneCheckPerRunTests(World):
    def test_many_calls_in_one_run_make_one_users_me_and_one_api_keys_me(self):
        reader = self.reader("read_or_import")
        for _ in range(4):
            reader.get_asset(ASSET)
        reader.extracted(SECOND)
        reader.verify_stored(ASSET, SHA1, len(DATA))
        reader.verify_original(ASSET, SHA1, len(DATA))
        self.assertEqual(b"".join(reader.original_chunks(ASSET, SHA1)), DATA)
        reader.managed_with_checksum(SHA1)
        reader.taken_near(1_700_000_000.0, 1.0)
        reader.custody_all([ASSET, SECOND])
        reader.custody_all([ASSET, SECOND], deadline=time.monotonic() + 30)
        self.assertEqual(self.checks(), (1, 1))
        self.assertGreater(len(self.fake.requests()), 10)

    def test_an_admin_key_is_checked_once_and_never_reads_the_grants(self):
        self.fake.state.admins = ("jo",)
        self.fake.state.permissions = ("asset.read",)
        reader = self.reader()
        for _ in range(3):
            reader.get_asset(ASSET)
        self.assertEqual(self.checks(), (1, 0))

    def test_the_all_form_is_checked_once_with_its_own_refusal_text(self):
        self.fake.state.permissions = ("all",)
        reader = immich.ManagedReader(self.client, KEY, OWNER, access="read", form="all")
        for _ in range(3):
            reader.get_asset(ASSET)
        self.assertEqual(self.checks(), (1, 1))
        self.fake.state.permissions = tuple(sorted(READ))
        fresh = immich.ManagedReader(self.client, KEY, OWNER, access="read", form="all")
        with self.assertRaisesRegex(immich.ImmichFailed, "exactly the all permission"):
            fresh.get_asset(ASSET)

    def calls(self):
        reader = self.reader()
        return (lambda: reader.get_asset(ASSET), lambda: list(reader.original_chunks(ASSET, SHA1)), lambda: reader.managed_with_checksum(SHA1),
                lambda: reader.taken_near(1_700_000_000.0, 1.0), lambda: reader.custody_all([ASSET]))

    def test_an_over_broad_key_is_refused_on_the_first_call_and_nothing_else_is_sent(self):
        for extra in ("asset.delete", "asset.update", "all", "adminUser.read"):
            self.fake.state.requests.clear()
            self.fake.state.permissions = (*sorted(READ), extra)
            for call in self.calls():
                with self.subTest(extra=extra), self.assertRaisesRegex(immich.ImmichFailed, READ_REFUSAL):
                    call()
            self.assertEqual(set(self.fake.requests()), {ME, KEYS})

    def test_the_wrong_owner_is_refused_with_its_text_and_nothing_else_is_sent(self):
        reader = self.reader(owner=OTHER)
        for _ in range(2):
            with self.assertRaisesRegex(immich.ImmichFailed, "does not belong to the expected person"):
                reader.get_asset(ASSET)
        self.assertEqual(set(self.fake.requests()), {ME})

    def test_a_failed_check_is_never_remembered(self):
        reader = self.reader()
        self.fake.state.permissions = (*sorted(READ), "asset.delete")
        with self.assertRaisesRegex(immich.ImmichFailed, READ_REFUSAL):
            reader.get_asset(ASSET)
        self.fake.state.permissions = tuple(sorted(READ))
        self.assertEqual(reader.get_asset(ASSET).id, ASSET)
        self.assertEqual(self.checks(), (2, 2))

    def test_a_pass_is_held_for_this_reader_and_not_for_the_next_run(self):
        self.reader().get_asset(ASSET)
        self.assertEqual(self.checks(), (1, 1))
        self.fake.state.permissions = (*sorted(READ), "asset.delete")
        with self.assertRaisesRegex(immich.ImmichFailed, READ_REFUSAL):
            self.reader().get_asset(ASSET)
        self.assertEqual(self.checks(), (2, 2))

    def test_a_reader_keeps_its_pass_through_a_change_that_no_call_has_failed_on(self):
        reader = self.reader()
        reader.get_asset(ASSET)
        self.fake.state.permissions = (*sorted(READ), "asset.delete")
        self.assertEqual(reader.get_asset(SECOND).id, SECOND)
        self.assertEqual(self.checks(), (1, 1))

    def test_a_reader_built_by_replace_with_a_deadline_shares_the_pass(self):
        reader = self.reader()
        reader.get_asset(ASSET)
        again = dataclasses.replace(reader, client=dataclasses.replace(self.client, deadline=time.monotonic() + 30))
        again.get_asset(SECOND)
        self.assertEqual(self.checks(), (1, 1))


class FailureRechecks(World):
    def inject(self, outcome):
        pending = {"left": 1}
        real = tls.urlopen
        if outcome in ("401", "403", "500"):
            def intercept(command, path, slug):
                if path == ASSET_READ[1] and pending["left"]:
                    pending["left"] -= 1
                    return int(outcome)
                return None
            self.fake.state.intercept = intercept
            return mock.patch.object(tls, "urlopen", wraps=real)

        def failing(url, **kwargs):
            if url.endswith(ASSET_READ[1]) and pending["left"]:
                pending["left"] -= 1
                raise {"timeout": TimeoutError("timed out"), "connection": ConnectionResetError("reset")}[outcome]
            return real(url, **kwargs)
        return mock.patch.object(tls, "urlopen", side_effect=failing)

    def settle(self, state):
        if state == "over_broad":
            self.fake.state.permissions = (*sorted(READ), "asset.update")
        elif state == "revoked":
            self.fake.state.people = []
        elif state == "rotated":
            self.fake.state.people = [dataclasses.replace(self.person, key=OTHER_KEY)]
        elif state == "reassigned":
            self.fake.state.people = [FakePerson("sam", OTHER, "lib-sam", KEY)]
        elif state == "admin":
            self.fake.state.admins = ("jo",)
            self.fake.state.permissions = ("asset.read", "asset.update")

    def test_every_failure_drops_the_pass_and_the_next_call_checks_in_full(self):
        verdicts = {"ok": None, "admin": None, "over_broad": READ_REFUSAL, "revoked": "Immich refused the person key \\(401\\)",
                    "rotated": "Immich refused the person key \\(401\\)", "reassigned": "does not belong to the expected person"}
        for outcome in ("401", "403", "500", "timeout", "connection"):
            for state, refusal in verdicts.items():
                with self.subTest(outcome=outcome, key=state):
                    self.setUp()
                    reader = self.reader()
                    reader.get_asset(ASSET)
                    self.assertEqual(self.checks(), (1, 1))
                    with self.inject(outcome), self.assertRaises(immich.ImmichFailed):
                        reader.get_asset(ASSET)
                    self.assertEqual(self.checks(), (1, 1))
                    self.settle(state)
                    self.fake.state.requests.clear()
                    self.fake.state.intercept = None
                    if refusal is None:
                        self.assertEqual(reader.get_asset(SECOND).id, SECOND)
                        self.assertEqual(self.seen(ME), 1)
                        self.assertEqual(self.seen(KEYS), 1 if state == "ok" else 0)
                    else:
                        with self.assertRaisesRegex(immich.ImmichFailed, refusal):
                            reader.get_asset(SECOND)
                        self.assertNotIn(("GET", f"/api/assets/{SECOND}"), self.fake.requests())
                        self.assertLessEqual(set(self.fake.requests()), {ME, KEYS})
                    self.fake.stop()

    def test_a_down_server_is_a_failure_that_ends_the_pass(self):
        reader = self.reader()
        reader.get_asset(ASSET)
        self.fake.mode("down")
        with self.assertRaises(immich.Unavailable):
            reader.get_asset(SECOND)
        self.fake.mode("ok")
        self.fake.state.permissions = (*sorted(READ), "asset.delete")
        with self.assertRaisesRegex(immich.ImmichFailed, READ_REFUSAL):
            reader.get_asset(SECOND)
        self.assertEqual(self.checks(), (2, 2))

    def test_a_missing_asset_is_a_failure_and_the_next_call_checks_in_full(self):
        reader = self.reader()
        reader.get_asset(ASSET)
        self.fake.state.assets = [asset for asset in self.fake.state.assets if asset.id != SECOND]
        with self.assertRaises(immich.ImmichFailed):
            reader.get_asset(SECOND)
        reader.get_asset(ASSET)
        self.assertEqual(self.checks(), (2, 2))

    def test_a_failed_search_and_a_failed_download_end_the_pass_too(self):
        reader = self.reader()
        reader.get_asset(ASSET)
        with mock.patch.object(immich.Client, "search_taken", side_effect=immich.Unavailable("down")), self.assertRaises(immich.Unavailable):
            reader.taken_near(1_700_000_000.0, 1.0)
        reader.get_asset(ASSET)
        self.assertEqual(self.checks(), (2, 2))
        with mock.patch.object(immich.Client, "original_chunks", side_effect=immich.Unavailable("down")), self.assertRaises(immich.Unavailable):
            list(reader.original_chunks(ASSET, SHA1))
        reader.get_asset(ASSET)
        self.assertEqual(self.checks(), (3, 3))

    def test_custody_all_ends_the_pass_when_a_read_fails_and_checks_before_the_next_read(self):
        reader = self.reader()
        reader.get_asset(ASSET)
        self.fake.state.intercept = lambda command, path, slug: 500 if path == f"/api/assets/{SECOND}" else None
        reads = reader.custody_all([SECOND, ASSET])
        self.assertFalse(reads.complete)
        self.fake.state.intercept = None
        self.fake.state.permissions = (*sorted(READ), "asset.delete")
        with self.assertRaisesRegex(immich.ImmichFailed, READ_REFUSAL):
            reader.get_asset(ASSET)

    def test_a_check_that_was_overtaken_by_a_failure_leaves_no_pass(self):
        reader = self.reader()
        real = immich.ManagedReader.verify_access

        def overtaken(self):
            real(self)
            self.passes.drop()
        with mock.patch.object(immich.ManagedReader, "verify_access", overtaken):
            reader.get_asset(ASSET)
        reader.get_asset(ASSET)
        self.assertEqual(self.checks(), (2, 2))


class NeverSharedTests(World):
    def test_two_keys_and_two_people_never_share_a_pass_even_through_one_holder(self):
        sam = FakePerson("sam", OTHER, "lib-sam", OTHER_KEY)
        self.fake.state.people = [self.person, sam]
        self.fake.add_asset(FakeAsset("55555555-5555-4555-8555-555555555555", OTHER, b"sams"))
        shared = immich.AccessPass()
        jo = self.reader(passes=shared)
        jo.get_asset(ASSET)
        self.assertEqual(self.checks(), (1, 1))
        self.fake.state.key_permissions = {OTHER_KEY: (*sorted(READ), "asset.delete")}
        with self.assertRaisesRegex(immich.ImmichFailed, READ_REFUSAL):
            self.reader(key=OTHER_KEY, owner=OTHER, passes=shared).get_asset("55555555-5555-4555-8555-555555555555")
        self.assertEqual(self.checks(), (2, 2))
        self.assertEqual(jo.get_asset(ASSET).id, ASSET)
        self.assertEqual(self.checks(), (3, 3))

    def test_a_rotated_key_in_one_holder_is_checked_again(self):
        shared = immich.AccessPass()
        self.reader(passes=shared).get_asset(ASSET)
        self.fake.state.people = [dataclasses.replace(self.person, key=OTHER_KEY)]
        self.reader(key=OTHER_KEY, passes=shared).get_asset(ASSET)
        self.assertEqual(self.checks(), (2, 2))
        self.reader(key=OTHER_KEY, passes=shared).get_asset(ASSET)
        self.assertEqual(self.checks(), (2, 2))

    def test_another_access_form_or_address_in_one_holder_is_checked_again(self):
        shared = immich.AccessPass()
        self.fake.state.permissions = tuple(sorted(IMPORT))
        self.reader("import", passes=shared).get_asset(ASSET)
        self.reader("read_or_import", passes=shared).get_asset(ASSET)
        self.assertEqual(self.checks(), (2, 2))
        with FakeImmich([FakePerson("jo", OWNER, "lib-jo", KEY)], ADMIN_KEY) as elsewhere:
            elsewhere.state.permissions = tuple(sorted(IMPORT))
            elsewhere.add_asset(FakeAsset(ASSET, OWNER, DATA))
            immich.ManagedReader(immich.Client(elsewhere.url, ADMIN_KEY, timeout=3), KEY, OWNER, access="read_or_import", passes=shared).get_asset(ASSET)
            self.assertEqual(elsewhere.requests().count(ME), 1)

    def test_readers_do_not_share_a_pass_unless_given_one_holder(self):
        first, second = self.reader(), self.reader()
        self.assertIsNot(first.passes, second.passes)
        first.get_asset(ASSET)
        second.get_asset(ASSET)
        self.assertEqual(self.checks(), (2, 2))


class UploadNeedsAPassTests(World):
    def importer(self, passes=None):
        self.fake.state.permissions = tuple(sorted(IMPORT))
        return self.reader("import", passes=passes)

    def posts(self):
        return [request for request in self.fake.requests() if request[0] == "POST"]

    def test_an_upload_runs_the_check_first_and_later_uploads_in_the_run_skip_it(self):
        reader = self.importer()
        sent = []
        for _ in range(3):
            reader.upload(upload_body(), lambda: sent.append(1))
        self.assertEqual((self.checks(), len(sent), self.posts().count(("POST", "/api/assets"))), ((1, 1), 3, 3))

    def test_an_over_broad_key_sends_neither_the_upload_nor_its_check_nor_a_read(self):
        reader = self.importer()
        self.fake.state.permissions = (*sorted(IMPORT), "asset.update")
        sent = []
        with self.assertRaisesRegex(immich.ImmichFailed, "approved import permissions"):
            reader.upload(upload_body(), lambda: sent.append(1))
        with self.assertRaisesRegex(immich.ImmichFailed, "approved import permissions"):
            reader.bulk_check(SHA1)
        self.assertEqual((sent, self.posts(), set(self.fake.requests())), ([], [], {ME, KEYS}))

    def test_another_readers_pass_does_not_allow_this_reader_to_upload(self):
        earlier = self.importer()
        earlier.get_asset(ASSET)
        self.fake.state.permissions = (*sorted(IMPORT), "all")
        sent = []
        with self.assertRaisesRegex(immich.ImmichFailed, "approved import permissions"):
            self.reader("import").upload(upload_body(), lambda: sent.append(1))
        self.assertEqual((sent, self.posts()), ([], []))

    def test_an_upload_after_a_failed_call_checks_again_and_a_now_bad_key_sends_nothing(self):
        reader = self.importer()
        reader.get_asset(ASSET)
        self.fake.state.intercept = lambda command, path, slug: 500 if path == f"/api/assets/{SECOND}" else None
        with self.assertRaises(immich.ImmichFailed):
            reader.get_asset(SECOND)
        self.fake.state.intercept = None
        self.fake.state.permissions = (*sorted(IMPORT), "asset.delete")
        sent = []
        with self.assertRaisesRegex(immich.ImmichFailed, "approved import permissions"):
            reader.upload(upload_body(), lambda: sent.append(1))
        self.assertEqual((sent, self.posts()), ([], []))

    def test_a_failed_upload_ends_the_pass(self):
        reader = self.importer()
        reader.upload(upload_body(), lambda: None)
        with mock.patch.object(immich.Client, "upload", side_effect=immich.UploadUncertain("answer lost")), self.assertRaises(immich.UploadUncertain):
            reader.upload(upload_body(), lambda: None)
        reader.bulk_check(SHA1)
        self.assertEqual(self.checks(), (2, 2))

    def test_the_sender_of_a_check_after_an_over_broad_change_is_not_called(self):
        reader = self.importer()
        reader.bulk_check(SHA1)
        reader.passes.drop()
        self.fake.state.permissions = (*sorted(IMPORT), "asset.update")
        with self.assertRaises(immich.ImmichFailed):
            reader.bulk_check(SHA1)
        self.assertEqual(len(self.posts()), 1)


class EnrichPassTests(World):
    def setUp(self):
        super().setUp()
        self.fake.state.permissions = ("all",)
        self.fake.state.assets[0].exif = {"description": None}
        self.fake.state.assets[1].exif = {"description": None}
        self.enricher = immich.EnrichReader(self.client, KEY, OWNER)

    def test_fills_in_one_run_check_once_and_a_refused_update_ends_the_pass(self):
        self.enricher.fill(ASSET, {"description": "one"}, lambda: None)
        self.enricher.fill(SECOND, {"description": "two"}, lambda: None)
        self.assertEqual(self.checks(), (1, 1))
        self.fake.state.permissions = ("asset.read",)
        self.fake.state.assets[0].exif = {"description": None}
        with self.assertRaises(immich.NotPermitted):
            self.enricher.fill(ASSET, {"description": "three"}, lambda: None)
        with self.assertRaisesRegex(immich.ImmichFailed, "exactly the all permission"):
            self.enricher.fill(SECOND, {"description": "four"}, lambda: None)
        self.assertEqual(self.checks(), (2, 2))
        self.assertEqual(len(self.fake.updates()), 2)

    def test_a_fill_refused_after_its_reads_ends_the_pass(self):
        self.enricher.fill(ASSET, {"description": "one"}, lambda: None)
        with self.assertRaises(immich.NotMissing):
            self.enricher.fill(ASSET, {"description": "again"}, lambda: None)
        self.fake.state.permissions = ("asset.read",)
        with self.assertRaisesRegex(immich.ImmichFailed, "exactly the all permission"):
            self.enricher.fill(SECOND, {"description": "two"}, lambda: None)
        self.assertEqual(self.checks(), (2, 2))


class PixelRunPassTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", KEY), FakePerson("sam", OTHER, "lib-sam", OTHER_KEY)], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.permissions = tuple(sorted(READ))
        self.fake.add_asset(FakeAsset(ASSET, OWNER, DATA))
        self.settings = dataclasses.replace(settings_from(DARKROOM_PIXEL_IMMICH_SOURCE="1", IMMICH_URL=self.fake.url, IMMICH_ADMIN_KEY=ADMIN_KEY), secret_key=SECRET)

    def person(self, slug, owner, key, number):
        return Person(id=number, slug=slug, immich_user_id=owner, immich_api_key_sealed=secretbox.seal(key, SECRET))

    def count(self, request):
        return self.fake.requests().count(request)

    def test_one_tick_checks_once_per_person_however_many_files_it_places(self):
        readers = jobs.pixel_readers(self.settings)
        jo = self.person("jo", OWNER, KEY, 1)
        for _ in range(5):
            self.assertEqual(b"".join(readers(jo).original_chunks(ASSET, SHA1)), DATA)
        self.assertEqual((self.count(ME), self.count(KEYS)), (1, 1))

    def test_the_next_tick_checks_again_and_two_people_never_share(self):
        jo, sam = self.person("jo", OWNER, KEY, 1), self.person("sam", OTHER, OTHER_KEY, 2)
        self.fake.add_asset(FakeAsset("55555555-5555-4555-8555-555555555555", OTHER, b"sams"))
        readers = jobs.pixel_readers(self.settings)
        readers(jo).get_asset(ASSET)
        readers(sam).get_asset("55555555-5555-4555-8555-555555555555")
        self.assertEqual((self.count(ME), self.count(KEYS)), (2, 2))
        self.fake.state.permissions = (*sorted(READ), "asset.delete")
        readers(jo).get_asset(ASSET)
        self.assertEqual((self.count(ME), self.count(KEYS)), (2, 2))
        with self.assertRaisesRegex(immich.ImmichFailed, "approved read or import permissions"):
            jobs.pixel_readers(self.settings)(jo).get_asset(ASSET)
        self.assertEqual((self.count(ME), self.count(KEYS)), (3, 3))

    def test_a_key_resealed_during_the_tick_is_checked_again(self):
        readers = jobs.pixel_readers(self.settings)
        jo = self.person("jo", OWNER, KEY, 1)
        readers(jo).get_asset(ASSET)
        self.fake.state.people[0] = dataclasses.replace(self.fake.state.people[0], key=OTHER_KEY)
        jo.immich_api_key_sealed = secretbox.seal(OTHER_KEY, SECRET)
        readers(jo).get_asset(ASSET)
        self.assertEqual((self.count(ME), self.count(KEYS)), (2, 2))
        jo.immich_api_key_sealed = secretbox.seal(KEY, SECRET)
        with self.assertRaisesRegex(immich.ImmichFailed, "refused the person key"):
            readers(jo).get_asset(ASSET)


if __name__ == "__main__":
    unittest.main()
