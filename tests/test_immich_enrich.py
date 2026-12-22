import hashlib
import io
import unittest
import urllib.error
from unittest import mock

from darkroom import tls
from darkroom.providers import immich
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
from tests.privacy import no_leaks

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
ASSET = "33333333-3333-4333-8333-333333333333"
LETTERED = "abcdef12-3456-4789-8abc-def123456789"
PERSON_KEY = "enrich-person-key-canary"
ADMIN_KEY = "enrich-admin-key-canary"
DATA = b"generated enrichment original bytes"
SHA1 = hashlib.sha1(DATA, usedforsecurity=False).hexdigest()
TEXT = "generated description canary text"
NAME = "private-file-name-canary.jpg"
READ_GRANTS = ("user.read", "server.about", "asset.read", "asset.download")
IMPORT_GRANTS = (*READ_GRANTS, "asset.upload")
FILL_GRANTS = (*IMPORT_GRANTS, "asset.update")
FILL_REFUSAL = "filling a photo in Immich requires exactly the approved import permissions and asset.update"
UNLISTED = (
    ("PUT", "/api/assets"), ("PATCH", f"/api/assets/{ASSET}"), ("PATCH", "/api/assets"), ("PUT", f"/api/assets/{ASSET}/metadata"),
    ("PUT", "/api/assets/metadata"), ("DELETE", "/api/assets/metadata"), ("PUT", "/api/assets/copy"), ("DELETE", f"/api/assets/{ASSET}"),
    ("DELETE", "/api/assets"), ("POST", "/api/assets"), ("POST", "/api/assets/bulk-upload-check"), ("POST", "/api/assets/jobs"),
    ("PUT", "/api/assets/not-a-uuid"), ("PUT", f"/api/assets/{LETTERED.upper()}"), ("PUT", f"/api/assets/{ASSET}/"),
    ("PUT", f"/api/assets/{ASSET}?x=1"), ("PUT", f"/api/assets/{ASSET}/original"), ("PUT", "/api/assets/../users"),
    ("DELETE", "/api/trash/empty"), ("POST", "/api/trash/restore"), ("POST", "/api/api-keys"), ("DELETE", "/api/api-keys/x"),
    ("POST", "/api/shared-links"), ("PUT", "/api/users/me"), ("GET", f"/api/assets/{ASSET}/thumbnail"),
)


class EnrichTests(unittest.TestCase):
    def setUp(self):
        self.person = FakePerson("jo", OWNER, "lib-jo", PERSON_KEY)
        self.fake = FakeImmich([self.person], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.permissions = FILL_GRANTS
        self.asset = self.fake.add_asset(FakeAsset(ASSET, OWNER, DATA, name=NAME, exif={"dateTimeOriginal": None, "timeZone": None, "latitude": None,
                                                                                        "longitude": None, "description": None}))
        self.client = immich.Client(self.fake.url, ADMIN_KEY, timeout=3)
        self.reader = immich.EnrichReader(self.client, PERSON_KEY, OWNER)
        self.sent = []

    def fill(self, text=TEXT, asset_id=ASSET, reader=None):
        (reader or self.reader).fill(asset_id, {"description": text}, lambda: self.sent.append(text))

    def writes(self):
        return [(method, path) for method, path in self.fake.requests() if method != "GET" and path != "/api/search/metadata"]

    def test_the_allowlist_has_one_changing_route_and_only_for_an_enriching_call(self):
        immich.require_allowed_request("PUT", f"/api/assets/{ASSET}", enriching=True)
        with self.assertRaises(immich.ImmichFailed):
            immich.require_allowed_request("PUT", f"/api/assets/{ASSET}")
        with self.assertRaises(immich.ImmichFailed):
            immich.require_allowed_request("PUT", f"/api/assets/{ASSET}", importing=True)
        with mock.patch.object(tls, "urlopen") as opened:
            for method, path in UNLISTED:
                for enriching in (True, False):
                    with self.subTest(method=method, path=path, enriching=enriching), self.assertRaises(immich.ImmichFailed):
                        self.client.call(method, path, key=PERSON_KEY, body={"description": TEXT}, enriching=enriching)
        opened.assert_not_called()
        self.assertEqual(self.fake.requests(), [])

    def test_no_other_verb_is_sent_with_the_enriching_flag(self):
        with mock.patch.object(tls, "urlopen") as opened:
            for verb in ("DELETE", "PATCH", "POST", "GET", "HEAD", "OPTIONS"):
                if verb == "GET":
                    continue
                with self.subTest(verb=verb), self.assertRaises(immich.ImmichFailed):
                    self.client.call(verb, f"/api/assets/{ASSET}", key=PERSON_KEY, enriching=True)
        opened.assert_not_called()

    def test_a_missing_description_is_filled_with_one_put_that_carries_only_the_description(self):
        self.fill()
        self.assertEqual(self.sent, [TEXT])
        self.assertEqual(self.fake.updates(), [(ASSET, {"description": TEXT})])
        self.assertEqual(self.writes(), [("PUT", f"/api/assets/{ASSET}")])
        self.assertEqual(self.asset.exif["description"], TEXT)
        self.assertEqual(self.asset.data, DATA)

    def test_a_whitespace_only_or_null_description_counts_as_missing(self):
        for present in ("", "  \n\t ", None):
            self.asset.exif["description"] = present
            self.fake.state.updates.clear()
            with self.subTest(present=present):
                self.fill()
                self.assertEqual(len(self.fake.updates()), 1)

    def test_a_present_description_is_never_overwritten(self):
        for present in ("the person typed this", " x ", "Google's different text", TEXT):
            self.asset.exif["description"] = present
            self.fake.state.requests.clear()
            self.sent.clear()
            with self.subTest(present=present), self.assertRaisesRegex(immich.NotMissing, "already has a description"):
                self.fill()
            self.assertEqual(self.writes(), [])
            self.assertEqual((self.sent, self.fake.updates(), self.asset.exif["description"]), ([], [], present))

    def test_a_description_that_is_not_text_counts_as_present(self):
        for odd in (0, 5, ["x"], {"a": 1}, True):
            self.asset.exif["description"] = odd
            with self.subTest(odd=odd), self.assertRaises(immich.NotMissing):
                self.fill()
        self.assertEqual((self.writes(), self.fake.updates()), ([], []))

    def test_an_asset_whose_metadata_was_not_read_yet_is_not_written(self):
        self.asset.exif = None
        with self.assertRaises(immich.ImmichFailed):
            self.fill()
        self.asset.exif = {}
        with self.assertRaises(immich.NotMissing):
            self.fill()
        self.assertEqual((self.writes(), self.sent), ([], []))

    def test_an_answer_that_leaves_out_the_description_or_the_live_photo_link_is_never_filled(self):
        for field in ("description", "livePhotoVideoId"):
            asset = self.fake.add_asset(FakeAsset(f"7777777{len(field) % 10}-7777-4777-8777-777777777777", OWNER, DATA + field.encode(),
                                                  exif={"dateTimeOriginal": None, "latitude": None, "description": None}))
            real = immich.Client.call

            def answer(client, method, path, *args, field=field, asset=asset, real=real, **kwargs):
                found = real(client, method, path, *args, **kwargs)
                if method == "GET" and path == f"/api/assets/{asset.id}" and isinstance(found, dict):
                    found.pop(field, None)
                    found.get("exifInfo", {}).pop(field, None)
                return found
            with self.subTest(field=field), mock.patch.object(immich.Client, "call", answer), self.assertRaises(immich.ImmichFailed):
                self.fill(asset_id=asset.id)
        self.assertEqual((self.fake.updates(), self.sent), ([], []))

    def test_a_second_fill_changes_nothing_and_sends_no_write(self):
        self.fill()
        self.fake.state.requests.clear()
        with self.assertRaises(immich.NotMissing):
            self.fill("another text for the same asset")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.fake.updates(), [(ASSET, {"description": TEXT})])
        self.assertEqual(self.asset.exif["description"], TEXT)

    def test_a_write_whose_answer_was_lost_is_not_sent_again_by_a_retry(self):
        self.fake.state.lose_updates = 1
        with self.assertRaises(immich.ImmichFailed):
            self.fill()
        self.assertEqual(self.asset.exif["description"], TEXT)
        with self.assertRaises(immich.NotMissing):
            self.fill()
        self.assertEqual(self.fake.updates(), [(ASSET, {"description": TEXT})])

    def test_a_write_the_server_ignored_looks_like_success_so_only_a_read_back_can_tell(self):
        self.fake.state.ignore_updates = True
        self.assertIsNone(self.reader.fill(ASSET, {"description": TEXT}, lambda: self.sent.append(TEXT)))
        self.assertEqual(len(self.fake.updates()), 0)
        self.assertEqual([m for m, _ in self.fake.requests()].count("PUT"), 1)
        self.assertIsNone(self.asset.exif["description"])
        self.assertIsNone(immich.ManagedReader(self.client, PERSON_KEY, OWNER, access="read_or_import").extracted(ASSET)[1].description)

    def test_a_body_with_a_blank_description_or_any_other_field_is_refused_before_any_request(self):
        bodies = ({}, {"description": None}, {"description": ""}, {"description": " \n"}, {"description": 5}, {"description": "a\x00b"},
                  {"description": TEXT, "isFavorite": True}, {"description": TEXT, "latitude": 1.0}, {"rating": 5},
                  {"visibility": "locked"}, {"livePhotoVideoId": OTHER}, {"Description": TEXT}, None, [], TEXT)
        for body in bodies:
            with self.subTest(body=body), self.assertRaises(immich.ImmichFailed):
                self.reader.fill(ASSET, body, lambda: self.sent.append("sent"))
        self.assertEqual((self.fake.requests(), self.sent), ([], []))

    def test_an_invalid_asset_id_is_refused_before_any_request(self):
        for asset_id in ("", "not-a-uuid", "../users", ASSET + "/original", LETTERED.upper(), None, 5):
            with self.subTest(asset_id=asset_id), self.assertRaises(immich.ImmichFailed):
                self.fill(asset_id=asset_id)
        self.assertEqual(self.fake.requests(), [])

    def test_the_key_must_list_exactly_the_import_grants_and_asset_update_and_any_other_is_refused_with_a_fixed_text_before_an_asset_is_read(self):
        for permissions in (READ_GRANTS, (*READ_GRANTS, "asset.update"), ("asset.update",), (), ("all",), ("all", "asset.read"), IMPORT_GRANTS, (*FILL_GRANTS, "all"),
                            (*FILL_GRANTS, "asset.delete"), (*FILL_GRANTS, "asset.statistics")):
            self.fake.state.permissions = permissions
            self.fake.state.requests.clear()
            with self.subTest(permissions=permissions), self.assertRaises(immich.ImmichFailed) as caught:
                self.fill()
            self.assertEqual(str(caught.exception), FILL_REFUSAL)
            self.assertNotIn(("GET", f"/api/assets/{ASSET}"), self.fake.requests())
            self.assertEqual((self.writes(), self.fake.updates(), self.sent), ([], [], []))

    def test_an_administrator_key_is_accepted_with_any_grants(self):
        self.fake.state.admins = ("jo",)
        for permissions in (("asset.update",), ("all",), ("asset.update", *READ_GRANTS)):
            self.fake.state.permissions = permissions
            self.asset.exif["description"] = None
            self.fake.state.updates.clear()
            with self.subTest(permissions=permissions):
                self.fill()
                self.assertEqual(len(self.fake.updates()), 1)

    def test_identity_answers_that_are_wrong_or_malformed_are_refused_before_an_asset_read(self):
        reader = immich.EnrichReader(self.client, PERSON_KEY, OTHER)
        with self.assertRaisesRegex(immich.ImmichFailed, "expected person"):
            reader.fill(ASSET, {"description": TEXT}, lambda: self.sent.append("sent"))
        self.assertEqual(self.fake.requests(), [("GET", "/api/users/me")])
        for answer in ({"id": OWNER}, {"id": OWNER, "isAdmin": "true"}, {"id": OWNER, "isAdmin": 1}, [], None):
            with self.subTest(answer=answer), mock.patch.object(immich.Client, "call", return_value=answer), self.assertRaises(immich.ImmichFailed):
                self.fill()
        self.assertEqual((self.fake.updates(), self.sent), ([], []))

    def test_assets_that_are_not_the_persons_managed_originals_are_refused_and_untouched(self):
        cases = {
            "trashed": dict(trashed=True), "offline": dict(offline=True), "external": dict(library_id="lib-x"),
            "live photo still": dict(live_video_id=OTHER), "hidden half": dict(visibility="hidden"), "archived": dict(visibility="archive"),
            "locked": dict(visibility="locked"),
        }
        for number, (name, change) in enumerate(cases.items()):
            asset = FakeAsset(f"4444444{number}-4444-4444-8444-444444444444", OWNER, DATA + name.encode(), exif={"description": None}, **change)
            self.fake.add_asset(asset)
            with self.subTest(name=name), self.assertRaises(immich.ImmichFailed):
                self.fill(asset_id=asset.id)
        foreign = self.fake.add_asset(FakeAsset("55555555-5555-4555-8555-555555555555", OTHER, DATA, exif={"description": None}))
        with self.assertRaises(immich.ImmichFailed):
            self.fill(asset_id=foreign.id)
        missing = "66666666-6666-4666-8666-666666666666"
        with self.assertRaises(immich.ImmichFailed):
            self.fill(asset_id=missing)
        self.assertEqual(self.fake.updates(), [])
        self.assertEqual(self.sent, [])

    def test_a_403_on_the_write_is_a_fixed_refusal_that_leaks_nothing(self):
        def deny(method, path, slug):
            return 403 if method == "PUT" else None
        self.fake.state.intercept = deny
        with no_leaks(self, PERSON_KEY, ADMIN_KEY, TEXT, NAME, self.fake.url) as _, self.assertRaises(immich.NotPermitted) as caught:
            self.fill()
        self.assertEqual(str(caught.exception), "the Immich key may not change this asset")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.fake.updates(), [])

    def test_a_key_that_lacks_asset_update_on_the_server_is_refused_by_immich_and_nothing_changes(self):
        self.fake.state.key_permissions = {PERSON_KEY: FILL_GRANTS}
        self.fake.state.permissions = READ_GRANTS
        self.fake.state.intercept = lambda method, path, slug: 403 if method == "PUT" else None
        with self.assertRaises(immich.NotPermitted):
            self.fill()
        self.assertIsNone(self.asset.exif["description"])

    def test_other_answers_to_the_write_fail_without_echoing_them(self):
        canary = "private-response-body-canary"
        replies = []
        with no_leaks(self, PERSON_KEY, ADMIN_KEY, TEXT, NAME, canary, replies=replies):
            replies.extend([repr(self.reader).encode(), repr(self.reader.reader).encode(), repr(self.client).encode()])
            real = tls.urlopen
            for status in (401, 400, 500):
                def answer(url, *, method, status=status, **kwargs):
                    if method == "PUT":
                        raise urllib.error.HTTPError(url, status, canary, {}, io.BytesIO(canary.encode()))
                    return real(url, method=method, **kwargs)
                with mock.patch.object(tls, "urlopen", side_effect=answer):
                    with self.assertRaises(immich.ImmichFailed) as caught:
                        self.fill()
                self.assertEqual(caught.exception.status, status)
                replies.append(str(caught.exception).encode())
                self.assertEqual(self.fake.updates(), [])

    def test_the_read_reader_has_no_way_to_send_a_put_even_with_a_key_that_may_update(self):
        reader = immich.ManagedReader(self.client, PERSON_KEY, OWNER, access="read_or_import")
        self.assertFalse(hasattr(reader, "fill") or hasattr(reader, "update_asset"))
        self.assertEqual(reader.get_asset(ASSET).sha1, SHA1)
        self.assertEqual(b"".join(reader.original_chunks(ASSET, SHA1)), DATA)
        self.assertEqual(reader.managed_with_checksum(SHA1), [ASSET])
        self.assertEqual({method for method, path in self.fake.requests() if path != "/api/search/metadata"}, {"GET"})
        self.assertEqual(self.writes(), [])

    def test_the_fill_grants_open_every_reader_that_takes_the_import_grants_and_never_the_read_only_one(self):
        for access in ("import", "read_or_import", "browse", "fill"):
            with self.subTest(access=access):
                self.assertEqual(immich.ManagedReader(self.client, PERSON_KEY, OWNER, access=access).get_asset(ASSET).id, ASSET)
        with self.assertRaisesRegex(immich.ImmichFailed, "only the approved read permissions"):
            immich.ManagedReader(self.client, PERSON_KEY, OWNER, access="read").get_asset(ASSET)

    def test_a_non_administrators_key_that_lists_all_is_refused_by_every_reader(self):
        for permissions in (("all",), ("all", *READ_GRANTS), ("all", *FILL_GRANTS)):
            self.fake.state.permissions = permissions
            for access in immich.MANAGED_GRANTS:
                with self.subTest(permissions=permissions, access=access), self.assertRaises(immich.ImmichFailed) as caught:
                    immich.ManagedReader(self.client, PERSON_KEY, OWNER, access=access).get_asset(ASSET)
                self.assertTrue(caught.exception.not_accepted)
        self.assertNotIn(("GET", f"/api/assets/{ASSET}"), self.fake.requests())

    def test_a_reader_that_fills_can_neither_upload_nor_trash(self):
        self.fake.state.admins = ("jo",)
        reader = immich.ManagedReader(self.client, PERSON_KEY, OWNER, access="fill")
        for refused in (lambda: reader.transfer_trash(ASSET), lambda: reader.bulk_check(SHA1), lambda: reader.upload(mock.sentinel.body, lambda: None)):
            with self.assertRaises(immich.ImmichFailed):
                refused()
        self.assertEqual(self.writes(), [])

    def test_whether_a_key_may_update_is_read_from_its_own_permissions_for_administrators_too(self):
        for admins in ((), ("jo",)):
            self.fake.state.admins = admins
            for permissions, may in ((("all",), True), (("asset.update",), True), (FILL_GRANTS, True), (IMPORT_GRANTS, False), (READ_GRANTS, False), ((), False),
                                     (("asset.updates", "All"), False)):
                self.fake.state.permissions = permissions
                self.fake.state.requests.clear()
                with self.subTest(admins=admins, permissions=permissions):
                    self.assertIs(self.reader.may_update(), may)
                    self.assertEqual(self.fake.requests(), [("GET", "/api/api-keys/me")])

    def test_an_answer_that_does_not_list_the_permissions_never_says_yes_or_no(self):
        for answer in (None, [], {}, {"permissions": "asset.update"}, {"permissions": ["asset.update", 5]}):
            with self.subTest(answer=answer), mock.patch.object(immich.Client, "call", return_value=answer), self.assertRaises(immich.ImmichFailed) as caught:
                self.reader.may_update()
            self.assertEqual((caught.exception.status, caught.exception.not_accepted), (None, False))

    def test_the_client_refuses_any_unchecked_body_and_any_verb_but_put_when_enriching(self):
        for body in ({"isFavorite": True}, {"rating": 5}, {"description": TEXT, "rating": 5}, {}, None, {"description": " "}):
            with self.subTest(body=body), self.assertRaises(immich.ImmichFailed):
                self.client.update_asset(PERSON_KEY, ASSET, body)
            with self.subTest(call=body), self.assertRaises(immich.ImmichFailed):
                self.client.call("PUT", f"/api/assets/{ASSET}", key=PERSON_KEY, body=body, enriching=True)
        with self.assertRaises(immich.ImmichFailed):
            self.client.call("GET", f"/api/assets/{ASSET}", key=PERSON_KEY, enriching=True)
        self.assertEqual(self.fake.requests(), [])

    def test_a_person_key_that_is_the_admin_key_or_an_invalid_owner_never_builds_a_reader(self):
        for key, owner in (("", OWNER), (ADMIN_KEY, OWNER), ("bad key", OWNER), (PERSON_KEY, "u-jo"), (PERSON_KEY, None)):
            with self.subTest(key=key, owner=owner), self.assertRaises(immich.ImmichFailed):
                immich.EnrichReader(self.client, key, owner)
        self.assertEqual(self.fake.requests(), [])

    def test_the_new_path_leaves_the_original_and_other_fields_alone(self):
        before = (self.asset.data, self.asset.name, self.asset.visibility, self.asset.live_video_id, self.asset.trashed, self.asset.library_id)
        self.fill()
        self.assertEqual(before, (self.asset.data, self.asset.name, self.asset.visibility, self.asset.live_video_id, self.asset.trashed, self.asset.library_id))
        self.assertEqual({k: v for k, v in self.asset.exif.items() if k != "description"},
                         {"dateTimeOriginal": None, "timeZone": None, "latitude": None, "longitude": None})
        self.assertEqual([asset.id for asset in self.fake.state.assets], [ASSET])

    def test_nothing_private_escapes_a_fill_or_a_refusal(self):
        replies = []
        with no_leaks(self, PERSON_KEY, ADMIN_KEY, TEXT, NAME, replies=replies):
            replies.extend([repr(self.reader).encode(), repr(self.client).encode()])
            self.fill()
            for call in (self.fill, lambda: self.fill(asset_id="66666666-6666-4666-8666-666666666666")):
                with self.assertRaises(immich.ImmichFailed) as caught:
                    call()
                replies.append(str(caught.exception).encode())
            self.fake.state.permissions = READ_GRANTS
            with self.assertRaises(immich.ImmichFailed) as caught:
                self.fill()
            replies.append(str(caught.exception).encode())


if __name__ == "__main__":
    unittest.main()
