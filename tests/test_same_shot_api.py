import io
import json
import unittest
import tempfile
from datetime import date
from pathlib import Path
from unittest import mock

from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom import tls
from darkroom.dates import utc_now
from darkroom.domain import demo, managed_metadata, same_shot, same_shot_resolution as resolution, thumbs, transfer_library
from darkroom.providers import immich
from darkroom.server import auth, routes
from darkroom.server.common import Principal
from darkroom.storage import db
from darkroom.storage import paths
from darkroom.storage.paths import Photos
from darkroom.storage.models import Export, ExportPart, GoogleAccount, TakeoutEntry, Event, ManagedAssetOrigin, ManagedBackfillItem, ManagedAssetVersion, ManagedImportIntent, ManagedImportReceipt, ManagedSameShotHold, MediaItem, Person, User
from tests.api_world import ApiCase
from tests.privacy import no_leaks
from tests.shared import fetch, settings_from, start_server

OWNER, OTHER_OWNER = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
FIRST, SECOND = "aaaaaaaa-aaaa-4aaa-8aaa-000000000001", "aaaaaaaa-aaaa-4aaa-8aaa-000000000002"
MISSING_CANDIDATE = "aaaaaaaa-aaaa-4aaa-8aaa-000000000009"
SHA = "b" * 40
FILE_NAME = "generated-same-shot-name-canary.jpg"
KEY = "generated-same-shot-key-canary-0123456789"
INSTANT = 1_457_173_800.0


def principal(email):
    return Principal("session", email.split("@")[0], email, email.split("@")[0], ())


def candidate(asset, **flags):
    return same_shot.Candidate(asset, SHA, "IMAGE", flags.pop("library", "managed"), INSTANT, flags.pop("camera", True), flags.pop("size", True), flags.pop("more_pixels", False))


class SameShotWorld(ApiCase):
    extra_env = {"IMMICH_URL": "http://immich.example.test"}

    def setUp(self):
        super().setUp()
        with Session(self.engine) as opened:
            jo = Person(name="Jo", slug="jo", email="jo@example.com", originals_path="jo/originals", google_only_path="jo/google-only", created=1.0,
                        immich_user_id=OWNER, immich_api_key_sealed="sealed")
            sam = Person(name="Sam", slug="sam", email="sam@example.com", originals_path="sam/originals", google_only_path="sam/google-only", created=1.0,
                         immich_user_id=OTHER_OWNER, immich_api_key_sealed="sealed")
            opened.add_all([jo, sam, User(sub="jo", email="jo@example.com", email_verified=True), User(sub="sam", email="sam@example.com", email_verified=True)])
            opened.flush()
            self.ids = {"jo": jo.id, "sam": sam.id}
            opened.add_all([ManagedImportIntent(id=1, person_id=jo.id, kind="backfill", owner_id=OWNER, resource_manifest="[]", created_at=1.0),
                            ManagedImportIntent(id=2, person_id=sam.id, kind="backfill", owner_id=OTHER_OWNER, resource_manifest="[]", created_at=1.0)])
            opened.commit()
        self.folder = self.photos / "jo" / "google-only" / "2016" / "03"
        self.folder.mkdir(parents=True)
        self.held = self.hold("jo", 1, [candidate(FIRST, more_pixels=True)], with_file=True)
        self.others = self.hold("sam", 2, [candidate(SECOND)])

    def hold(self, slug, intent, found, edited=False, crowded=False, with_file=False):
        with Session(self.engine) as opened:
            number = opened.scalars(select(MediaItem.id)).all()
            item_id = (max(number) if number else 0) + 1
            path = f"{slug}/google-only/2016/03/{FILE_NAME}" if with_file else f"{slug}/google-only/2016/03/other-{item_id}.jpg"
            if with_file:
                Image.new("RGB", (64, 48), (200, 30, 30)).save(self.folder / FILE_NAME, "JPEG")
            opened.add(MediaItem(id=item_id, person_id=self.ids[slug], source="takeout", path=path, sha1=f"{item_id:040x}", bytes=5, indexed_at=1.0))
            intended = managed_metadata.Intended("single", "IMAGE", INSTANT, -480, "media", None, None, None, None, None, (), None)
            key = f"backfill:media-item:{item_id}"
            receipt = ManagedImportReceipt(intent_id=intent, resource_key=key, compound_key=key, source_sha1=f"{item_id:040x}", expected_bytes=5,
                                           expected_metadata=managed_metadata.snapshot(intended), metadata_hold=same_shot.HOLD, updated_at=1.0)
            opened.add(receipt)
            opened.flush()
            owner = OWNER if slug == "jo" else OTHER_OWNER
            row = ManagedSameShotHold(person_id=self.ids[slug], owner_id=owner, receipt_id=receipt.id, found_at=1.0, candidates=same_shot.snapshot(same_shot.Verdict(tuple(found), crowded, edited)))
            opened.add(row)
            opened.commit()
            return row.id

    def as_person(self, email):
        return mock.patch.object(auth, "LOCAL_OWNER", principal(email))

    def get(self, path):
        status, headers, body = fetch(self.base, "GET", path)
        return status, headers, body

    def listed(self, email="jo@example.com"):
        with self.as_person(email):
            return self.call("GET", "/api/same-shot")

    def decide(self, hold_id, body, email="jo@example.com", path=None):
        with self.as_person(email):
            return self.call("POST", path or f"/api/same-shot/{hold_id}/resolve", body)

    def row(self, hold_id):
        with Session(self.engine) as opened:
            hold = opened.get(ManagedSameShotHold, hold_id)
            receipt = opened.get(ManagedImportReceipt, hold.receipt_id)
            return hold.status, hold.resolved_by, hold.asset_id, receipt.metadata_hold

    def events(self):
        with Session(self.engine) as opened:
            return opened.execute(select(Event.type, Event.subject, Event.detail).where(Event.type == "same_shot_resolved").order_by(Event.id)).all()

    def unchanged(self, hold_id, status="pending", held=same_shot.HOLD):
        self.assertEqual(self.row(hold_id)[0::3], (status, held))
        self.assertEqual(self.events(), [])


class ListTests(SameShotWorld):
    def test_the_list_shows_only_the_signed_in_persons_own_holds_with_what_the_command_shows(self):
        status, body = self.listed()
        self.assertEqual(status, 200)
        self.assertEqual((body["ready"], body["reason"], body["total"], body["bulk"], body["immich_url"]), (True, None, 1, 0, "http://immich.example.test"))
        (row,) = body["holds"]
        self.assertEqual((row["id"], row["taken"], row["edited"], row["crowded"], row["source"], row["bulk"]), (self.held, "2016-03-05T02:30:00-08:00", False, False, "backfill", False))
        self.assertEqual(row["candidates"], [{"asset_id": FIRST, "library": "managed", "kind": "IMAGE", "camera": True, "size": True, "more_pixels": True, "locked": False}])
        other = self.listed("sam@example.com")[1]
        self.assertEqual([each["id"] for each in other["holds"]], [self.others])
        self.assertNotIn(FIRST, json.dumps(other))

    def test_the_list_is_the_commands_list(self):
        with Session(self.engine) as opened:
            jo = opened.get(Person, self.ids["jo"])
            expected = resolution.listing(opened, jo)
        (row,) = self.listed()[1]["holds"]
        self.assertEqual((row["id"], row["taken"], row["edited"], row["crowded"], [{key: value for key, value in each.items() if key != "locked"} for each in row["candidates"]]),
                         (expected[0]["id"], expected[0]["taken"], expected[0]["edited"], expected[0]["crowded"], expected[0]["candidates"]))

    def test_an_edited_copy_a_crowded_window_and_a_decided_hold_are_shown_or_left_out_as_the_command_does(self):
        edited = self.hold("jo", 1, [candidate(SECOND, camera=False, size=False)], edited=True)
        crowded = self.hold("jo", 1, [], crowded=True)
        rows = {each["id"]: each for each in self.listed()[1]["holds"]}
        self.assertEqual((rows[edited]["edited"], rows[edited]["candidates"][0]["camera"], rows[edited]["candidates"][0]["size"]), (True, False, False))
        self.assertEqual((rows[crowded]["crowded"], rows[crowded]["candidates"]), (True, []))
        self.assertEqual(self.decide(crowded, {"action": "upload"})[0], 200)
        self.assertNotIn(crowded, [each["id"] for each in self.listed()[1]["holds"]])

    def test_a_signed_in_person_darkroom_does_not_know_gets_nothing_and_a_reason(self):
        status, body = self.listed("nobody@example.com")
        self.assertEqual((status, body["ready"], body["holds"], body["total"]), (200, False, [], 0))
        self.assertIn("sign-in email must match", body["reason"])

    def test_a_person_with_no_holds_gets_an_empty_ready_list(self):
        with Session(self.engine) as opened:
            opened.add(Person(name="Kit", slug="kit", email="kit@example.com", originals_path="k", google_only_path="g", created=1.0))
            opened.add(User(sub="kit", email="kit@example.com", email_verified=True))
            opened.commit()
        status, body = self.listed("kit@example.com")
        self.assertEqual((status, body["ready"], body["holds"], body["total"]), (200, True, [], 0))

    def test_an_email_the_provider_did_not_verify_is_nobody(self):
        with Session(self.engine) as opened:
            opened.get(User, "jo").email_verified = False
            opened.commit()
        self.assertEqual(self.listed()[1]["ready"], False)

    def test_a_candidate_darkroom_already_relies_on_is_shown_as_one_that_cannot_be_undone(self):
        self.assertEqual(self.listed()[1]["holds"][0]["candidates"][0]["locked"], False)
        with Session(self.engine) as opened:
            version = ManagedAssetVersion(person_id=self.ids["jo"], owner_id=OWNER, asset_id=FIRST, sha1=SHA, bytes=5, kind="IMAGE", state="bytes_verified", metadata_snapshot="{}",
                                          seen_at=1.0, bytes_verified_at=1.0)
            opened.add(version)
            opened.flush()
            opened.add(ManagedBackfillItem(person_id=self.ids["jo"], item_id=1, outcome="mapped", version_id=version.id, checked_at=1.0, since=1.0))
            opened.commit()
        self.assertEqual(self.listed()[1]["holds"][0]["candidates"][0]["locked"], True)
        found = asset = immich.Asset(FIRST, OWNER, None, SHA, "x.jpg", "IMAGE", "timeline", None, False, False)
        with mock.patch.object(resolution, "read_back", return_value=(found, 5)):
            self.assertEqual(self.decide(self.held, {"action": "represented", "asset_id": asset.id})[0], 200)
        status, reply = self.decide(self.held, {"action": "undo"})
        self.assertEqual((status, reply["error"]), (409, resolution.DEPENDED))
        self.assertEqual(self.row(self.held)[0], "represented")

    def test_the_list_is_capped_and_says_how_many_wait(self):
        for _ in range(3):
            self.hold("jo", 1, [candidate(SECOND)])
        with mock.patch("darkroom.server.api.same_shot.LIMIT", 2):
            body = self.listed()[1]
        self.assertEqual((len(body["holds"]), body["total"]), (2, 4))


class ResolveTests(SameShotWorld):
    def test_upload_releases_the_photo_records_who_decided_and_undo_puts_it_back(self):
        with no_leaks(self, FILE_NAME, KEY, replies=self.replies):
            status, body = self.decide(self.held, {"action": "upload"})
        self.assertEqual((status, body), (200, {"hold": {"id": self.held, "status": "upload"}}))
        self.assertEqual(self.row(self.held), ("upload", self.ids["jo"], None, None))
        self.assertEqual(self.events(), [("same_shot_resolved", f"receipt {self.held}", f"hold {self.held} upload, by person {self.ids['jo']}")])
        self.assertEqual(self.listed()[1]["holds"], [])
        status, body = self.decide(self.held, {"action": "undo"})
        self.assertEqual((status, body["hold"]["status"]), (200, "pending"))
        self.assertEqual(self.row(self.held), ("pending", None, None, same_shot.HOLD))
        self.assertEqual([each["id"] for each in self.listed()[1]["holds"]], [self.held])

    def test_the_route_and_the_command_share_one_implementation(self):
        with mock.patch.object(resolution, "act", wraps=resolution.act) as acted:
            self.decide(self.held, {"action": "upload"})
        self.assertEqual(acted.call_count, 1)
        self.assertEqual(acted.call_args.args[5:8], ("upload", None, self.ids["jo"]))

    def test_already_in_immich_reads_the_asset_back_and_records_the_version_and_a_takeout_origin(self):
        found = immich.Asset(FIRST, OWNER, None, SHA, "x.jpg", "IMAGE", "timeline", None, False, False)
        with mock.patch.object(resolution, "read_back", return_value=(found, 9)) as read:
            status, body = self.decide(self.held, {"action": "represented", "asset_id": FIRST})
        self.assertEqual((status, body["hold"]), (200, {"id": self.held, "status": "represented"}))
        self.assertEqual(read.call_args.args[5]["asset_id"], FIRST)
        self.assertEqual(self.row(self.held), ("represented", self.ids["jo"], FIRST, same_shot.HOLD))
        with Session(self.engine) as opened:
            version = opened.scalars(select(ManagedAssetVersion)).one()
            origin = opened.scalars(select(ManagedAssetOrigin)).one()
            self.assertEqual((version.asset_id, version.state, version.bytes, origin.kind, origin.source_key), (FIRST, "bytes_verified", 9, "takeout", f"same-shot:{self.held}"))
        self.assertEqual(self.decide(self.held, {"action": "undo"})[1]["hold"]["status"], "pending")
        with Session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(ManagedAssetOrigin)).all(), [])

    def test_immich_that_cannot_be_asked_or_a_gone_asset_changes_nothing_and_says_so(self):
        with mock.patch.object(resolution, "read_back", side_effect=resolution.Unavailable(resolution.UNAVAILABLE)):
            status, body = self.decide(self.held, {"action": "represented", "asset_id": FIRST})
        self.assertEqual((status, body["error"]), (503, resolution.UNAVAILABLE))
        self.unchanged(self.held)
        with mock.patch.object(resolution, "read_back", side_effect=resolution.Conflict(resolution.GONE)):
            status, body = self.decide(self.held, {"action": "represented", "asset_id": FIRST})
        self.assertEqual((status, body["error"]), (409, resolution.GONE))
        self.unchanged(self.held)
        with Session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(ManagedAssetVersion)).all(), [])

    def test_every_refusal_the_command_has_is_an_answer_here_and_changes_nothing(self):
        crowded = self.hold("jo", 1, [], crowded=True)
        external = self.hold("jo", 1, [candidate(SECOND, library="external")])
        cases = {
            "an unknown action": (self.held, {"action": "delete"}, 422, "the action must be one of upload, represented, undo"),
            "an asset on upload": (self.held, {"action": "upload", "asset_id": FIRST}, 422, resolution.NO_ASSET),
            "an asset on undo": (self.held, {"action": "undo", "asset_id": FIRST}, 422, resolution.NO_ASSET),
            "no asset": (self.held, {"action": "represented"}, 422, resolution.NEEDS_ASSET),
            "an empty asset": (self.held, {"action": "represented", "asset_id": ""}, 422, resolution.NEEDS_ASSET),
            "an asset that is not a candidate": (self.held, {"action": "represented", "asset_id": MISSING_CANDIDATE}, 422, resolution.NOT_A_CANDIDATE),
            "another person's asset": (self.held, {"action": "represented", "asset_id": SECOND}, 422, resolution.NOT_A_CANDIDATE),
            "a crowded window": (crowded, {"action": "represented", "asset_id": FIRST}, 409, resolution.CROWDED),
            "a candidate not in Immich's own storage": (external, {"action": "represented", "asset_id": SECOND}, 409, resolution.NOT_MANAGED),
            "nothing to undo": (self.held, {"action": "undo"}, 409, resolution.NOTHING_TO_UNDO),
        }
        with mock.patch.object(resolution, "read_back", side_effect=AssertionError("Immich must not be asked")):
            for name, (hold_id, body, expected_status, message) in cases.items():
                with self.subTest(name):
                    status, reply = self.decide(hold_id, body)
                    self.assertEqual((status, reply["error"]), (expected_status, message))
        self.unchanged(self.held)

    def test_a_decided_hold_is_not_decided_twice(self):
        self.assertEqual(self.decide(self.held, {"action": "upload"})[0], 200)
        for body in ({"action": "upload"}, {"action": "represented", "asset_id": FIRST}):
            status, reply = self.decide(self.held, body)
            self.assertEqual((status, reply["error"]), (409, resolution.NOT_PENDING))
        self.assertEqual(self.row(self.held)[0], "upload")

    def test_a_photo_already_sent_cannot_be_undone(self):
        self.assertEqual(self.decide(self.held, {"action": "upload"})[0], 200)
        with Session(self.engine) as opened:
            hold = opened.get(ManagedSameShotHold, self.held)
            opened.get(ManagedImportReceipt, hold.receipt_id).send_attempts = 1
            opened.commit()
        status, reply = self.decide(self.held, {"action": "undo"})
        self.assertEqual((status, reply["error"]), (409, resolution.SENT))
        self.assertEqual(self.row(self.held)[0], "upload")

    def test_another_persons_hold_is_not_found_and_stays_as_it_was(self):
        for body in ({"action": "upload"}, {"action": "undo"}, {"action": "represented", "asset_id": SECOND}):
            with self.subTest(body):
                status, reply = self.decide(self.others, body)
                self.assertEqual((status, reply["error"]), (404, "no such same-shot photo"))
        self.assertEqual(self.row(self.others), ("pending", None, None, same_shot.HOLD))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.decide(self.held, {"action": "upload"}, "sam@example.com")[0], 404)
        self.assertEqual(self.row(self.held)[0], "pending")

    def test_a_person_darkroom_does_not_know_cannot_decide_anything(self):
        for path_id in (self.held, self.others):
            status, reply = self.decide(path_id, {"action": "upload"}, "nobody@example.com")
            self.assertEqual((status, reply["error"]), (404, "no such same-shot photo"))
        self.assertEqual(self.events(), [])

    def test_bad_ids_are_not_found(self):
        for bad in ("abc", "0x10", "-1", "1.5", "99999", "1" * 13, "%20"):
            with self.subTest(bad):
                status, reply = self.decide(0, {"action": "upload"}, path=f"/api/same-shot/{bad}/resolve")
                self.assertEqual((status, reply["error"]), (404, "no such same-shot photo"))
        self.assertEqual(self.events(), [])

    def test_a_bad_body_is_refused_before_anything_is_read(self):
        with self.as_person("jo@example.com"):
            cases = {"not json": {"raw": b"{"}, "a list": {"raw": b"[]"}, "no action": {"body": {}}, "an action that is a number": {"body": {"action": 3}},
                     "an asset that is a number": {"body": {"action": "represented", "asset_id": 5}}, "a huge body": {"raw": b'{"action": "' + b"x" * 5000 + b'"}'}}
            for name, kwargs in cases.items():
                with self.subTest(name):
                    status, reply = self.call("POST", f"/api/same-shot/{self.held}/resolve", **kwargs)
                    self.assertEqual(status, 400, reply)
            status, reply = self.call("POST", f"/api/same-shot/{self.held}/resolve", {"action": "upload", "person_id": self.ids["sam"]})
            self.assertEqual((status, reply["error"]), (422, "the request has a field that no decision takes"))
        self.unchanged(self.held)

    def test_the_decision_is_made_by_the_signed_in_person_whatever_the_body_says(self):
        self.decide(self.held, {"action": "upload"})
        self.assertEqual(self.row(self.held)[1], self.ids["jo"])


class BulkTests(SameShotWorld):
    def test_with_nothing_eligible_nothing_is_decided_and_it_says_how_many_were_left(self):
        status, body = self.decide(0, {"hold_ids": [self.held]}, path="/api/same-shot/bulk")
        self.assertEqual((status, body), (200, {"resolved": 0, "left": 1, "unavailable": 0}))
        self.unchanged(self.held)
        self.unchanged(self.others)

    def test_with_more_than_a_page_of_holds_it_settles_only_the_ones_it_was_given(self):
        for _ in range(100):
            self.hold("jo", 1, [candidate(FIRST)])
        listed = self.listed()[1]
        self.assertEqual((len(listed["holds"]), listed["total"]), (100, 101))
        shown = [each["id"] for each in listed["holds"]]
        left_out = next(each for each in range(1, 200) if each not in shown and self.row(each)[0] == "pending" and each != self.others)

        def eligible(opened, person, hold):
            return FIRST if hold.person_id == person.id else None

        found = immich.Asset(FIRST, OWNER, None, SHA, "x.jpg", "IMAGE", "timeline", None, False, False)
        with mock.patch.object(resolution, "tier2_asset", side_effect=eligible), mock.patch.object(resolution, "read_back", return_value=(found, 5)):
            status, body = self.decide(0, {"hold_ids": shown}, path="/api/same-shot/bulk")
        self.assertEqual((status, body), (200, {"resolved": 100, "left": 0, "unavailable": 0}))
        self.assertEqual(self.row(left_out)[0], "pending")
        self.assertEqual(self.row(self.others)[0], "pending")

    def test_another_persons_hold_id_in_the_list_is_ignored(self):
        def eligible(opened, person, hold):
            return FIRST if hold.person_id == person.id else None

        found = immich.Asset(FIRST, OWNER, None, SHA, "x.jpg", "IMAGE", "timeline", None, False, False)
        with mock.patch.object(resolution, "tier2_asset", side_effect=eligible), mock.patch.object(resolution, "read_back", return_value=(found, 5)):
            status, body = self.decide(0, {"hold_ids": [self.others, self.held]}, path="/api/same-shot/bulk")
        self.assertEqual((status, body), (200, {"resolved": 1, "left": 0, "unavailable": 0}))
        self.assertEqual(self.row(self.others), ("pending", None, None, same_shot.HOLD))
        self.assertEqual(self.row(self.held)[0], "represented")

    def test_it_is_the_commands_bulk_action_and_acts_only_for_the_signed_in_person(self):
        with mock.patch.object(resolution, "tier2", wraps=resolution.tier2) as bulk:
            self.decide(0, {"hold_ids": [self.held]}, path="/api/same-shot/bulk")
        self.assertEqual((bulk.call_count, bulk.call_args.args[3].id, bulk.call_args.args[4]), (1, self.ids["jo"], self.ids["jo"]))

    def test_it_takes_only_the_ids_it_was_shown_and_needs_a_known_person(self):
        for body in ({}, {"hold_ids": []}, {"hold_ids": "1"}, {"hold_ids": [True]}, {"hold_ids": [1], "person": 2}, {"hold_ids": list(range(1, 102))}):
            with self.subTest(body):
                self.assertEqual(self.decide(0, body, path="/api/same-shot/bulk")[0], 400)
        status, body = self.decide(0, {"hold_ids": [1]}, "nobody@example.com", path="/api/same-shot/bulk")
        self.assertEqual((status, body["error"]), (404, "no such same-shot photo"))

    def test_an_immich_that_cannot_be_asked_is_counted_not_hidden(self):
        with mock.patch.object(resolution, "tier2", return_value=resolution.Bulk(1, 2, 3)):
            status, body = self.decide(0, {"hold_ids": [self.held]}, path="/api/same-shot/bulk")
        self.assertEqual((status, body), (200, {"resolved": 1, "left": 2, "unavailable": 3}))


class ThumbnailTests(SameShotWorld):
    def photo(self, hold_id, email="jo@example.com"):
        with self.as_person(email):
            return self.get(f"/api/same-shot/{hold_id}/photo/thumb")

    def candidate_picture(self, hold_id, asset, email="jo@example.com"):
        with self.as_person(email):
            return self.get(f"/api/same-shot/{hold_id}/candidates/{asset}/thumb")

    def test_the_photo_darkroom_holds_is_shown_as_a_picture_and_never_by_name(self):
        status, headers, body = self.photo(self.held)
        self.assertEqual((status, headers["Content-Type"], headers["Cache-Control"], headers["X-Content-Type-Options"]), (200, "image/jpeg", "private, no-cache", "nosniff"))
        with Image.open(io.BytesIO(body)) as picture:
            self.assertEqual(picture.format, "JPEG")
        self.assertNotIn(FILE_NAME.encode(), body)

    def test_another_persons_photo_and_a_missing_file_and_bad_ids_are_not_found(self):
        for hold_id, email in ((self.others, "jo@example.com"), (self.held, "sam@example.com"), (self.held, "nobody@example.com"), (99999, "jo@example.com")):
            with self.subTest((hold_id, email)):
                self.assertEqual(self.photo(hold_id, email)[0], 404)
        (self.folder / FILE_NAME).unlink()
        self.assertEqual(self.photo(self.held)[0], 404)
        with self.as_person("jo@example.com"):
            self.assertEqual(self.get("/api/same-shot/abc/photo/thumb")[0], 404)

    def test_a_file_outside_the_persons_folder_or_behind_a_link_is_never_served(self):
        outside = self.photos / "sam" / "google-only"
        outside.mkdir(parents=True)
        Image.new("RGB", (8, 8)).save(outside / "theirs.jpg", "JPEG")
        with Session(self.engine) as opened:
            item = opened.scalars(select(MediaItem).where(MediaItem.person_id == self.ids["jo"])).one()
            item.path = "sam/google-only/theirs.jpg"
            opened.commit()
        self.assertEqual(self.photo(self.held)[0], 404)
        with Session(self.engine) as opened:
            item = opened.scalars(select(MediaItem).where(MediaItem.person_id == self.ids["jo"])).one()
            item.path = f"jo/google-only/2016/03/{FILE_NAME}"
            opened.commit()
        (self.folder / FILE_NAME).unlink()
        (self.folder / FILE_NAME).symlink_to(outside / "theirs.jpg")
        self.assertEqual(self.photo(self.held)[0], 404)

    def test_a_candidate_is_shown_only_through_its_own_hold_and_the_signed_in_persons_key(self):
        shown = thumbs.Thumb("e" * 40, thumbs.placeholder())

        class Source:
            def thumbnail(self, asset_id, known_tags=frozenset()):
                self.asked = asset_id
                return shown

        source = Source()
        with mock.patch.object(transfer_library, "open_source", return_value=source) as opened_source:
            status, headers, _ = self.candidate_picture(self.held, FIRST)
            self.assertEqual((status, headers["Content-Type"], headers["ETag"], source.asked), (200, "image/jpeg", f'"{shown.etag}"', FIRST))
            self.assertEqual(opened_source.call_args.args[1].id, self.ids["jo"])
            asked = source.asked
            for hold_id, asset, email in ((self.others, SECOND, "jo@example.com"), (self.held, SECOND, "jo@example.com"), (self.held, MISSING_CANDIDATE, "jo@example.com"),
                                          (self.held, "not-an-id", "jo@example.com"), (self.held, FIRST, "sam@example.com"), (self.held, FIRST, "nobody@example.com"),
                                          (99999, FIRST, "jo@example.com")):
                with self.subTest((hold_id, asset, email)):
                    self.assertEqual(self.candidate_picture(hold_id, asset, email)[0], 404)
            self.assertEqual(source.asked, asked)

    def test_a_candidate_of_a_hold_made_for_another_immich_user_is_not_shown(self):
        with Session(self.engine) as opened:
            opened.get(Person, self.ids["jo"]).immich_user_id = OTHER_OWNER
            opened.commit()
        with mock.patch.object(transfer_library, "open_source", side_effect=AssertionError("must not open Immich")):
            self.assertEqual(self.candidate_picture(self.held, FIRST)[0], 404)

    def test_a_missing_key_or_an_immich_outage_is_an_answer_not_a_broken_page(self):
        with mock.patch.object(transfer_library, "open_source", side_effect=transfer_library.NotReady("no_key", transfer_library.NO_KEY)):
            status, _, body = self.candidate_picture(self.held, FIRST)
            self.assertEqual((status, json.loads(body)["error"]), (409, transfer_library.NO_KEY))
        broken = mock.Mock()
        broken.thumbnail.side_effect = immich.Unavailable("Immich could not be reached")
        with mock.patch.object(transfer_library, "open_source", return_value=broken):
            self.assertEqual(self.candidate_picture(self.held, FIRST)[0], 503)
        broken.thumbnail.side_effect = LookupError("gone")
        with mock.patch.object(transfer_library, "open_source", return_value=broken):
            self.assertEqual(self.candidate_picture(self.held, FIRST)[0], 404)

    def test_a_picture_the_browser_already_has_is_not_sent_again(self):
        source = mock.Mock()
        source.thumbnail.return_value = thumbs.Thumb("e" * 40, None)
        with mock.patch.object(transfer_library, "open_source", return_value=source):
            with self.as_person("jo@example.com"):
                status, _, body = fetch(self.base, "GET", f"/api/same-shot/{self.held}/candidates/{FIRST}/thumb", {"If-None-Match": f'"{"e" * 40}"'})
        self.assertEqual((status, body), (304, b""))


class ImportPhotoTests(SameShotWorld):
    def setUp(self):
        super().setUp()
        with Session(self.engine) as opened:
            opened.add(GoogleAccount(id=1, email="jo.photos@example.test", default_person_id=self.ids["jo"], created=1.0))
            opened.flush()
            opened.add(Export(id=1, account_id=1, kind="manual"))
            opened.flush()
            opened.add(ExportPart(export_id=1, number=1))
            opened.flush()
            self.name = "12345.jpg"
            opened.add(TakeoutEntry(id=1, export_id=1, part_number=1, name="Takeout/x.jpg", kind="media", bytes=5, crc32=1, outcome="placed", listed_at=1.0,
                                    held_path=f"_inbox/jo/held/export-1/{self.name}"))
            opened.commit()
        folder = paths.held_copy_path(Photos(self.photos), "jo", "export-1", self.name)
        folder.parent.mkdir(parents=True)
        Image.new("RGB", (32, 24), (10, 120, 200)).save(folder, "JPEG")
        self.imported = self.hold("jo", 1, [candidate(FIRST)])
        self.point(self.imported, "takeout-entry:1")

    def point(self, hold_id, key):
        with Session(self.engine) as opened:
            opened.get(ManagedImportReceipt, opened.get(ManagedSameShotHold, hold_id).receipt_id).resource_key = key
            opened.commit()

    def photo(self, hold_id):
        with self.as_person("jo@example.com"):
            return self.get(f"/api/same-shot/{hold_id}/photo/thumb")[0]

    def test_a_held_copy_of_an_import_is_shown(self):
        self.assertEqual(self.photo(self.imported), 200)

    def test_the_peoples_card_counts_held_photos_from_both_sources_and_only_the_persons_own(self):
        with self.as_person("jo@example.com"):
            status, body = self.call("GET", "/api/immich/people")
        self.assertEqual(status, 200)
        held = {each["person_id"]: sum(row["count"] for row in each["backfill"]["held"]) for each in body["people"]}
        self.assertEqual((held[self.ids["jo"]], held[self.ids["sam"]]), (2, 1))

    def test_a_held_copy_that_is_missing_foreign_or_malformed_is_not_shown(self):
        for held in (None, "_inbox/sam/held/export-1/" + self.name, "_inbox/jo/held/export-2/" + self.name, "elsewhere/jo/held/export-1/" + self.name, "_inbox/jo/held/export-1/../x.jpg"):
            with self.subTest(held):
                with Session(self.engine) as opened:
                    opened.get(TakeoutEntry, 1).held_path = held
                    opened.commit()
                self.assertEqual(self.photo(self.imported), 404)

    def test_an_entry_or_item_that_does_not_exist_or_is_another_persons_is_not_shown(self):
        for key in ("takeout-entry:99", "takeout-entry:x", "backfill:media-item:99", "backfill:media-item:x", "other:1"):
            with self.subTest(key):
                self.point(self.imported, key)
                self.assertEqual(self.photo(self.imported), 404)
        with Session(self.engine) as opened:
            opened.add(MediaItem(id=50, person_id=self.ids["sam"], source="takeout", path="sam/google-only/x.jpg", sha1="c" * 40, bytes=5, indexed_at=1.0))
            opened.commit()
        self.point(self.imported, "backfill:media-item:50")
        self.assertEqual(self.photo(self.imported), 404)
        self.point(self.imported, "takeout-entry:1")
        with Session(self.engine) as opened:
            opened.get(TakeoutEntry, 1).held_path = f"_inbox/jo/held/export-1/{self.name}"
            opened.commit()
        self.assertEqual(self.photo(self.imported), 200)


class RouteTests(SameShotWorld):
    def test_every_route_needs_a_session(self):
        for method, path in (("GET", "/api/same-shot"), ("GET", "/api/same-shot/1/photo/thumb"), ("GET", f"/api/same-shot/1/candidates/{FIRST}/thumb"),
                             ("POST", "/api/same-shot/1/resolve"), ("POST", "/api/same-shot/bulk")):
            found = routes.find(method, path)
            self.assertEqual(found.auth, "session", path)

    def test_nothing_private_reaches_the_log_or_a_reply_it_should_not(self):
        with no_leaks(self, FILE_NAME, KEY):
            self.listed()
            self.decide(self.held, {"action": "represented", "asset_id": MISSING_CANDIDATE})
            with mock.patch.object(resolution, "read_back", side_effect=resolution.Unavailable(resolution.UNAVAILABLE)):
                self.decide(self.held, {"action": "represented", "asset_id": FIRST})
            self.decide(self.held, {"action": "upload"})
            self.decide(self.held, {"action": "undo"})
            self.decide(0, {"hold_ids": [self.held]}, path="/api/same-shot/bulk")
        names = "\n".join(reply.decode() for reply in self.replies if reply)
        self.assertNotIn(FILE_NAME, names)



class DemoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.engine = db.make_engine(f"sqlite:///{root / 'demo.db'}")
        self.addCleanup(self.engine.dispose)
        db.Base.metadata.create_all(self.engine)
        (root / "photos").mkdir()
        settings = settings_from(DARKROOM_DEMO="1", DARKROOM_PHOTOS_ROOT=str(root / "photos"))
        with db.session(self.engine) as opened, mock.patch.object(tls, "urlopen", side_effect=AssertionError):
            demo.seed(opened, Photos(root / "photos"), settings, date(2026, 6, 15))
            token = demo.sign_in(opened, settings, utc_now().timestamp())
        self.base, _ = start_server(self, settings, self.engine)
        self.headers = {"Cookie": f"{auth.SESSION_COOKIE}={token}", "Content-Type": "application/json"}
        demo.ASSET_GONE["down"] = False
        self.addCleanup(demo.ASSET_GONE.update, {"down": False})

    def send(self, method, path, body=None):
        status, headers, reply = fetch(self.base, method, path, self.headers, None if body is None else json.dumps(body).encode())
        return status, headers, reply

    def listed(self):
        status, _, reply = self.send("GET", "/api/same-shot")
        self.assertEqual(status, 200)
        return json.loads(reply)

    def test_the_demo_member_has_made_up_holds_with_a_picture_on_each_side_and_one_that_can_be_settled_in_bulk(self):
        body = self.listed()
        self.assertEqual((body["ready"], body["total"], body["bulk"]), (True, len(demo.SAME_SHOTS), 1))
        self.assertEqual([len(each["candidates"]) for each in body["holds"]], [len(spec.candidates) for spec in demo.SAME_SHOTS])
        for row in body["holds"]:
            self.assertEqual(self.send("GET", f"/api/same-shot/{row['id']}/photo/thumb")[0], 200)
            for each in row["candidates"]:
                status, headers, data = self.send("GET", f"/api/same-shot/{row['id']}/candidates/{each['asset_id']}/thumb")
                self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
                with Image.open(io.BytesIO(data)) as picture:
                    self.assertEqual(picture.format, "JPEG")
        self.assertEqual(self.send("GET", f"/api/same-shot/{body['holds'][0]['id']}/candidates/{demo.demo_asset(4999)}/thumb")[0], 404)

    def test_each_choice_works_on_the_demo_and_the_reset_puts_them_all_back(self):
        first, second, *_ = self.listed()["holds"]
        self.assertEqual(json.loads(self.send("POST", f"/api/same-shot/{first['id']}/resolve", {"action": "upload"})[2])["hold"]["status"], "upload")
        asset = second["candidates"][0]["asset_id"]
        self.assertEqual(json.loads(self.send("POST", f"/api/same-shot/{second['id']}/resolve", {"action": "represented", "asset_id": asset})[2])["hold"]["status"], "represented")
        status, _, reply = self.send("POST", "/api/same-shot/bulk", {"hold_ids": [each["id"] for each in self.listed()["holds"]]})
        self.assertEqual((status, json.loads(reply)), (200, {"resolved": 1, "left": len(demo.SAME_SHOTS) - 3, "unavailable": 0}))
        self.assertEqual(self.listed()["total"], len(demo.SAME_SHOTS) - 3)
        self.assertEqual(self.send("POST", "/api/demo/same-shot", {"state": "reset"})[0], 200)
        self.assertEqual((self.listed()["total"], self.listed()["bulk"]), (len(demo.SAME_SHOTS), 1))

    def test_with_asset_gone_a_decision_that_reads_it_is_refused_and_changes_nothing(self):
        row = self.listed()["holds"][0]
        self.assertEqual(self.send("POST", "/api/demo/same-shot", {"state": "asset_gone"})[0], 200)
        status, _, reply = self.send("POST", f"/api/same-shot/{row['id']}/resolve", {"action": "represented", "asset_id": row["candidates"][0]["asset_id"]})
        self.assertEqual((status, json.loads(reply)["error"]), (409, resolution.GONE))
        self.assertEqual(self.listed()["total"], len(demo.SAME_SHOTS))
        self.assertEqual(self.send("POST", "/api/demo/same-shot", {"state": "asset_back"})[0], 200)
        self.assertEqual(self.send("POST", f"/api/same-shot/{row['id']}/resolve", {"action": "represented", "asset_id": row["candidates"][0]["asset_id"]})[0], 200)

    def test_the_imports_only_state_takes_the_exception_line_away_and_reset_brings_it_back(self):
        def lines():
            with db.session(self.engine) as opened:
                return opened.query(ManagedBackfillItem).filter(ManagedBackfillItem.reason == "same_shot").count()

        before = lines()
        self.assertEqual(before, len(demo.SAME_SHOTS))
        self.assertEqual(self.send("POST", "/api/demo/same-shot", {"state": "imports_only"})[0], 200)
        self.assertEqual((lines(), self.listed()["total"]), (0, len(demo.SAME_SHOTS)))
        self.assertEqual(self.send("POST", "/api/demo/same-shot", {"state": "reset"})[0], 200)
        self.assertEqual(lines(), before)

    def test_the_demo_switch_refuses_what_it_does_not_know(self):
        for body in ({}, {"state": "sideways"}):
            self.assertEqual(self.send("POST", "/api/demo/same-shot", body)[0], 400)

    def test_a_server_that_is_not_the_demo_refuses_the_switch(self):
        base, _ = start_server(self, settings_from(DARKROOM_ALLOW_NO_AUTH="1"), None)
        self.assertEqual(fetch(base, "POST", "/api/demo/same-shot", {"Content-Type": "application/json", "Origin": base}, b'{"state": "reset"}')[0], 404)
