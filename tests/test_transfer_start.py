import dataclasses
import json
import tempfile
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest import mock

from sqlalchemy import func, select

from darkroom.domain import demo, thumbs, transfer_engine, transfer_library, transfer_view
from darkroom.providers import immich
from darkroom import tls
from darkroom.dates import utc_now
from darkroom.server import auth
from darkroom.server.common import Principal
from darkroom.storage import db
from darkroom.storage.paths import Photos
from darkroom.storage.models import Event, Person, Transfer, TransferItem, User
from tests import test_transfer_cameras as cameras
from tests.api_world import ApiCase
from tests.fakes.immich import FakeAsset, extract
from tests.fixtures import media as fixtures
from tests.privacy import no_leaks
from tests.shared import fetch, settings_from, start_server

GRANTS = ("asset.download", "asset.read", "asset.upload", "server.about", "user.read")
NO_PAUSE = transfer_engine.Tools(pause=lambda seconds: None)
NOW = 1_800_000_000.0
DELETE = ("DELETE", "/api/assets")


class StartCase(cameras.TransferCase):
    def setUp(self):
        super().setUp()
        self.fake.state.permissions = GRANTS
        self.fake.state.key_permissions[cameras.KEY] = (*GRANTS, "asset.statistics")
        self.fake.state.admins = ("jo",)
        self.jo = self.person_signed_in()
        self.sam = self.person("Sam Example", email="sam@example.com", immich_user_id=cameras.OTHER, immich_api_key=cameras.OTHER_KEY)
        self.counter = 0
        self.folder = self.photos

    def photo(self, owner=cameras.OWNER):
        self.counter += 1
        path = fixtures.make_jpeg(self.folder / f"scratch-{self.counter}.jpg", taken=f"2021:03:0{self.counter} 10:00:00", offset="+01:00", gps=(45.4, 12.3),
                                  colour=(self.counter, 9, 9))
        data = path.read_bytes()
        path.unlink()
        return self.fake.add_asset(FakeAsset(str(uuid.uuid4()), owner, data, name=f"IMG_{7000 + self.counter}.JPG", exif=extract(data, None)))

    def start(self, assets, recipient=None):
        wanted = self.sam["id"] if recipient is None else recipient
        return self.call("POST", "/api/transfer/transfers", {"recipient": wanted, "photos": [asset.id if hasattr(asset, "id") else asset for asset in assets]})

    def tick(self, times=1):
        with db.session(self.engine) as opened:
            for step in range(times):
                transfer_engine.run_all(opened, self.settings, NOW + step, immich.Client.at(self.settings), NO_PAUSE)

    def count(self, model):
        with db.session(self.engine) as opened:
            return opened.execute(select(func.count()).select_from(model)).scalar_one()

    def deletes(self):
        return [request for request in self.fake.requests() if request == DELETE]


class StartTests(StartCase):
    def test_starting_plans_one_item_per_photo_and_moves_nothing_yet(self):
        first, second = self.photo(), self.photo()
        status, body = self.start([first, second])
        self.assertEqual(status, 201)
        self.assertEqual((body["planned"], body["reopened"], body["refused"], body["skipped"]), (2, 0, 0, 0))
        self.assertEqual((body["transfer"]["recipient"], body["transfer"]["state"], body["transfer"]["counts"]["planned"], body["transfer"]["counts"]["total"]),
                         ("Sam Example", "active", 2, 2))
        self.assertEqual(self.deletes(), [])
        self.assertEqual([path for method, path in self.fake.requests() if method == "POST"], [])
        self.assertEqual([asset for asset in self.fake.state.assets if asset.owner_id == cameras.OTHER], [])

    def test_the_job_then_moves_each_photo_and_the_result_shows_it(self):
        first, second = self.photo(), self.photo()
        transfer_id = self.start([first, second])[1]["transfer"]["id"]
        self.tick(times=8)
        status, body = self.call("GET", f"/api/transfer/transfers/{transfer_id}")
        self.assertEqual(status, 200)
        self.assertEqual([item["state"] for item in body["items"]], ["trashed", "trashed"])
        self.assertEqual([item["photo"] for item in body["items"]], [first.id, second.id])
        self.assertEqual((body["transfer"]["state"], body["transfer"]["counts"]["trashed"]), ("finished", 2))
        self.assertEqual(len(self.deletes()), 2)
        self.assertEqual(len([asset for asset in self.fake.state.assets if asset.owner_id == cameras.OTHER]), 2)
        self.assertTrue(all(asset.trashed for asset in (first, second)))

    def test_a_person_whose_key_is_not_an_administrators_is_told_so_and_nothing_is_planned(self):
        self.fake.state.admins = ()
        asset = self.photo()
        status, body = self.start([asset])
        self.assertEqual((status, body["code"], body["error"]), (409, "not_admin", transfer_engine.NOT_ADMIN))
        self.assertEqual((self.count(Transfer), self.count(TransferItem)), (0, 0))
        self.assertEqual(self.deletes(), [])
        self.assertEqual([path for method, path in self.fake.requests() if method == "POST"], [])
        self.assertFalse(asset.trashed)

    def test_a_key_with_more_than_its_grants_that_is_not_an_administrators_is_refused_the_same_way_and_nothing_is_planned(self):
        self.fake.state.admins = ()
        self.fake.state.key_permissions[cameras.KEY] = (*GRANTS, "asset.delete")
        status, body = self.start([self.photo()])
        self.assertEqual((status, body["code"], body["error"]), (409, "not_admin", transfer_engine.NOT_ADMIN))
        self.assertEqual((self.count(Transfer), self.deletes()), (0, []))

    def test_another_persons_photo_is_refused_and_neither_copied_nor_trashed(self):
        mine, theirs = self.photo(), self.photo(owner=cameras.OTHER)
        status, body = self.start([mine, theirs])
        self.assertEqual((status, body["planned"], body["refused"]), (201, 1, 1))
        detail = self.call("GET", f"/api/transfer/transfers/{body['transfer']['id']}")[1]
        by_photo = {item["photo"]: item for item in detail["items"]}
        self.assertEqual((by_photo[theirs.id]["state"], by_photo[theirs.id]["reason"]), ("refused", "not an available photo of this person"))
        self.tick(times=8)
        self.assertFalse(theirs.trashed)
        self.assertEqual(len(self.deletes()), 1)
        self.assertEqual(len([asset for asset in self.fake.state.assets if asset.owner_id == cameras.OTHER]), 2)

    def test_a_photo_that_does_not_exist_is_refused_with_a_reason(self):
        status, body = self.start([str(uuid.uuid4()), self.photo()])
        self.assertEqual((status, body["planned"], body["refused"]), (201, 1, 1))
        self.assertEqual(body["transfer"]["counts"]["refused"], 1)

    def test_starting_the_same_photos_again_plans_nothing_and_says_they_were_skipped(self):
        assets = [self.photo(), self.photo()]
        self.start(assets)
        status, body = self.start(assets)
        self.assertEqual((status, body["transfer"], body["skipped"], body["planned"]), (200, None, 2, 0))
        self.assertEqual(self.count(Transfer), 1)

    def test_a_photo_that_was_refused_is_planned_again_when_asked(self):
        other = self.photo(owner=cameras.OTHER)
        self.start([other])
        first = self.call("GET", "/api/transfer/transfers")[1]["transfers"]
        self.assertEqual([found["counts"]["total"] for found in first], [1])
        other.owner_id = cameras.OWNER
        status, body = self.start([other])
        self.assertEqual((status, body["reopened"], body["planned"]), (201, 1, 0))
        listed = self.call("GET", "/api/transfer/transfers")[1]["transfers"]
        self.assertEqual([found["counts"]["total"] for found in listed], [1])
        self.assertEqual(listed[0]["id"], body["transfer"]["id"])

    def test_starting_drops_the_cached_camera_list_so_the_next_one_is_read_fresh(self):
        self.add(1)
        self.cameras()
        self.assertTrue(transfer_library.LISTINGS.entries)
        self.start([self.photo()])
        self.assertEqual(transfer_library.LISTINGS.entries, {})

    def test_the_start_event_is_recorded_with_counts_only(self):
        self.start([self.photo()])
        with db.session(self.engine) as opened:
            found = opened.execute(select(Event).where(Event.type == "transfer_planned")).scalars().all()
        self.assertEqual(len(found), 1)
        self.assertNotIn("IMG_", found[0].detail)


class KeptThumbnailTests(StartCase):
    def thumb(self, wanted):
        status, headers, data = fetch(self.base, "GET", f"/api/transfer/photos/{wanted}/thumb")
        self.replies.append(data)
        return status, headers, data

    def moved(self, warm=True):
        asset = self.photo()
        if warm:
            self.assertEqual(self.thumb(asset.id)[0], 200)
        self.start([asset])
        self.tick(times=8)
        self.assertTrue(asset.trashed)
        return asset

    def test_a_trashed_source_still_shows_its_cached_picture(self):
        asset = self.photo()
        live = self.thumb(asset.id)
        self.start([asset])
        self.tick(times=8)
        self.assertTrue(asset.trashed)
        status, headers, data = self.thumb(asset.id)
        self.assertEqual((status, data, headers["ETag"]), (200, live[2], live[1]["ETag"]))

    def test_a_trashed_source_with_no_cached_picture_shows_the_placeholder_not_an_error(self):
        asset = self.moved(warm=False)
        status, headers, data = self.thumb(asset.id)
        self.assertEqual((status, data, headers.get("ETag")), (200, thumbs.placeholder(), None))

    def test_a_trashed_source_answers_a_matching_etag_with_304(self):
        asset = self.photo()
        tag = self.thumb(asset.id)[1]["ETag"]
        self.start([asset])
        self.tick(times=8)
        status, _, data = fetch(self.base, "GET", f"/api/transfer/photos/{asset.id}/thumb", {"If-None-Match": tag})
        self.assertEqual((status, data), (304, b""))

    def test_another_persons_transfer_item_is_not_served(self):
        theirs = self.photo(owner=cameras.OTHER)
        self.thumb(theirs.id)
        with db.session(self.engine, writing=True) as opened:
            stranger = Transfer(source_person_id=self.sam["id"], target_person_id=self.jo["id"], created_at=1.0, updated_at=1.0)
            opened.add(stranger)
            opened.flush()
            opened.add(TransferItem(transfer_id=stranger.id, source_person_id=self.sam["id"], source_asset_id=theirs.id, source_sha1="1" * 40, state="trashed",
                                    trash_requested_at=1.0, trashed_at=1.0, created_at=1.0, updated_at=1.0))
        self.assertEqual(self.thumb(theirs.id)[0], 404)

    def test_an_id_that_is_in_none_of_the_persons_items_is_a_404(self):
        self.assertEqual(self.thumb(str(uuid.uuid4()))[0], 404)
        asset = self.moved()
        self.assertEqual(self.thumb(str(uuid.uuid4()))[0], 404)
        self.assertEqual(self.thumb(asset.id)[0], 200)

    def test_a_photo_that_is_still_readable_is_served_as_before(self):
        asset = self.photo()
        self.start([asset])
        status, headers, data = self.thumb(asset.id)
        self.assertEqual((status, data[:2], bool(headers["ETag"])), (200, b"\xff\xd8", True))

    def test_the_key_is_checked_before_a_kept_picture_is_served(self):
        asset = self.moved()
        self.fake.mode("401")
        status, _, data = self.thumb(asset.id)
        self.assertEqual(status, 502)
        self.assertNotIn(b"\xff\xd8", data)

    def test_a_kept_picture_is_not_served_to_a_sign_in_that_matches_no_person(self):
        asset = self.moved()
        with db.session(self.engine, writing=True) as opened:
            opened.get(User, cameras.EMAIL).email_verified = False
        self.assertEqual(self.thumb(asset.id)[0], 409)

    def test_a_cached_picture_that_no_longer_decodes_is_the_placeholder(self):
        asset = self.moved()
        folder = self.settings.data_dir / "cache" / "transfer-thumbs"
        for found in folder.rglob("*.jpg"):
            found.write_bytes(b"not a picture")
        status, _, data = self.thumb(asset.id)
        self.assertEqual((status, data), (200, thumbs.placeholder()))

    def test_the_demo_source_has_no_kept_pictures(self):
        with self.assertRaises(LookupError):
            demo.TransferSource().kept(demo.transfer_shots()[0].asset.id, "1" * 40)
        with self.assertRaises(transfer_library.NoSuchPhoto):
            transfer_library.ImmichSource(mock.Mock()).kept("not-an-id", "1" * 40)


class RefusedStartTests(StartCase):
    def refused(self, body, status, text=None):
        self.assertEqual(self.call("POST", "/api/transfer/transfers", body)[0], status, body)
        self.assertEqual((self.count(Transfer), self.deletes()), (0, []))

    def test_a_body_that_is_not_a_recipient_and_a_list_of_photo_ids_is_a_400(self):
        good = str(uuid.uuid4())
        self.refused({"photos": [good]}, 400)
        self.refused({"recipient": self.sam["id"]}, 400)
        self.refused({"recipient": "Sam", "photos": [good]}, 400)
        self.refused({"recipient": True, "photos": [good]}, 400)
        self.refused({"recipient": 0, "photos": [good]}, 400)
        self.refused({"recipient": self.sam["id"], "photos": good}, 400)
        self.refused({"recipient": self.sam["id"], "photos": ["../../etc/passwd"]}, 400)
        self.refused({"recipient": self.sam["id"], "photos": [1]}, 400)
        self.refused({"recipient": self.sam["id"], "photos": [good.upper()]}, 400)
        self.assertEqual(self.call("POST", "/api/transfer/transfers", raw=b"not json")[0], 400)
        self.assertEqual(self.call("POST", "/api/transfer/transfers", raw=b"[]")[0], 400)

    def test_more_photos_than_one_transfer_takes_is_a_400_with_the_limit(self):
        ids = [str(uuid.uuid4()) for _ in range(transfer_view.MOST_PER_START + 1)]
        status, body = self.call("POST", "/api/transfer/transfers", {"recipient": self.sam["id"], "photos": ids})
        self.assertEqual((status, body["error"]), (400, transfer_view.TOO_MANY))
        self.assertEqual(self.count(Transfer), 0)

    def test_no_photos_is_refused(self):
        status, body = self.start([])
        self.assertEqual((status, body["code"], body["error"]), (409, "refused", transfer_view.NO_PHOTOS))
        self.assertEqual(self.count(Transfer), 0)

    def test_the_signed_in_person_cannot_be_the_receiver(self):
        status, body = self.start([self.photo()], recipient=self.jo["id"])
        self.assertEqual((status, body["code"], body["error"]), (409, "refused", transfer_view.NO_RECIPIENT))
        self.assertEqual(self.count(Transfer), 0)

    def test_a_receiver_who_does_not_exist_or_has_no_immich_key_is_refused(self):
        keyless = self.person("Kit Example", email="kit@example.com")
        for wanted in (999_999, keyless["id"]):
            status, body = self.start([self.photo()], recipient=wanted)
            self.assertEqual((status, body["code"], body["error"]), (409, "refused", transfer_view.NO_RECIPIENT))
        self.assertEqual((self.count(Transfer), self.deletes()), (0, []))

    def test_a_receiver_who_is_the_same_immich_user_is_refused_and_nothing_moves(self):
        twin = self.person("Twin Example", email="twin@example.com", immich_user_id=cameras.OWNER, immich_api_key=cameras.KEY)
        status, body = self.start([self.photo()], recipient=twin["id"])
        self.assertEqual((status, body["code"]), (409, "refused"))
        self.assertEqual((self.count(Transfer), self.deletes()), (0, []))

    def test_a_sign_in_that_matches_no_person_cannot_start_one(self):
        with db.session(self.engine, writing=True) as opened:
            opened.get(User, cameras.EMAIL).email_verified = False
        marked = len(self.fake.requests())
        status, body = self.start([self.photo()])
        self.assertEqual((status, body), (409, {"error": transfer_library.NO_PERSON}))
        self.assertEqual(self.count(Transfer), 0)
        self.assertEqual(self.fake.requests()[marked:], [])

    def test_an_immich_that_is_down_is_a_503_and_nothing_is_planned(self):
        asset = self.photo()
        self.fake.mode("down")
        status, body = self.start([asset])
        self.assertEqual(status, 503)
        self.assertIn("Immich", body["error"])
        self.assertEqual(self.count(Transfer), 0)

    def test_a_person_with_a_key_that_cannot_be_read_is_refused_with_a_message(self):
        with db.session(self.engine, writing=True) as opened:
            opened.get(Person, self.jo["id"]).immich_api_key_sealed = "not-a-sealed-key"
        status, body = self.start([self.photo()])
        self.assertEqual(status, 502)
        self.assertNotIn("not-a-sealed-key", str(body))
        self.assertEqual(self.count(Transfer), 0)

    def test_no_immich_address_is_a_clear_message(self):
        with mock.patch.object(transfer_engine, "readers_of", side_effect=immich.NotConfigured("Immich is not configured")):
            status, body = self.start([self.photo()])
        self.assertEqual((status, self.count(Transfer)), (502, 0))
        self.assertIn("Immich", body["error"])


class ReadTests(StartCase):
    def test_the_list_holds_only_the_signed_in_persons_transfers_newest_first(self):
        self.start([self.photo()])
        self.start([self.photo()])
        with db.session(self.engine, writing=True) as opened:
            stranger = Transfer(source_person_id=self.sam["id"], target_person_id=self.jo["id"], created_at=1.0, updated_at=1.0)
            opened.add(stranger)
            opened.flush()
            stranger_id = stranger.id
        status, body = self.call("GET", "/api/transfer/transfers")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["transfers"]), 2)
        self.assertGreater(body["transfers"][0]["id"], body["transfers"][1]["id"])
        self.assertNotIn(stranger_id, [found["id"] for found in body["transfers"]])

    def test_another_persons_transfer_and_one_that_does_not_exist_are_404s(self):
        with db.session(self.engine, writing=True) as opened:
            stranger = Transfer(source_person_id=self.sam["id"], target_person_id=self.jo["id"], created_at=1.0, updated_at=1.0)
            opened.add(stranger)
            opened.flush()
            opened.add(TransferItem(transfer_id=stranger.id, source_person_id=self.sam["id"], source_asset_id="secret-asset-canary", source_sha1="1" * 40, created_at=1.0,
                                    updated_at=1.0))
            stranger_id = stranger.id
        for wanted in (stranger_id, 999_999, "abc", "1" * 40):
            status, body = self.call("GET", f"/api/transfer/transfers/{wanted}")
            self.assertEqual((status, body), (404, {"error": "no such transfer"}), wanted)
            self.assertNotIn("secret-asset-canary", str(body))

    def test_a_sign_in_that_matches_no_person_reads_nothing(self):
        with db.session(self.engine, writing=True) as opened:
            opened.get(User, cameras.EMAIL).email_verified = False
        self.assertEqual(self.call("GET", "/api/transfer/transfers")[0], 409)
        self.assertEqual(self.call("GET", "/api/transfer/transfers/1")[0], 409)

    def test_a_held_item_says_why_and_counts_as_held(self):
        transfer_id = self.start([self.photo(), self.photo()])[1]["transfer"]["id"]
        with db.session(self.engine, writing=True) as opened:
            first = opened.execute(select(TransferItem).order_by(TransferItem.id)).scalars().first()
            first.state, first.reason = "verified", transfer_engine.PIXEL_HOLD
        body = self.call("GET", f"/api/transfer/transfers/{transfer_id}")[1]
        self.assertEqual([(item["state"], item["held"]) for item in body["items"]], [("verified", True), ("planned", False)])
        self.assertEqual(body["items"][0]["reason"], transfer_engine.PIXEL_HOLD)
        self.assertEqual((body["transfer"]["counts"]["held"], body["transfer"]["counts"]["verified"], body["transfer"]["counts"]["planned"]), (1, 1, 1))

    def test_a_failed_item_shows_its_reason_and_a_live_photo_is_marked(self):
        transfer_id = self.start([self.photo(), self.photo()])[1]["transfer"]["id"]
        with db.session(self.engine, writing=True) as opened:
            first = opened.execute(select(TransferItem).order_by(TransferItem.id)).scalars().first()
            first.state, first.reason = "refused", transfer_engine.DRIFTED
            first.video_asset_id, first.video_sha1 = str(uuid.uuid4()), "2" * 40
        body = self.call("GET", f"/api/transfer/transfers/{transfer_id}")[1]
        self.assertEqual((body["items"][0]["state"], body["items"][0]["reason"], body["items"][0]["live"], body["items"][0]["held"]),
                         ("refused", transfer_engine.DRIFTED, True, False))
        self.assertFalse(body["items"][1]["live"])
        self.assertEqual((body["transfer"]["counts"]["refused"], body["transfer"]["counts"]["held"]), (1, 0))

    def test_no_key_and_no_other_persons_photo_leaks_from_any_reply(self):
        mine, theirs = self.photo(), self.photo(owner=cameras.OTHER)
        with no_leaks(self, cameras.KEY, cameras.OTHER_KEY, cameras.SECRET_NAME, database=self.engine, replies=self.replies):
            transfer_id = self.start([mine, theirs])[1]["transfer"]["id"]
            self.tick(times=8)
            self.call("GET", "/api/transfer/transfers")
            self.call("GET", f"/api/transfer/transfers/{transfer_id}")
            self.fake.state.admins = ()
            self.start([self.photo()])


class DemoStartTests(ApiCase):
    def setUp(self):
        super().setUp()
        demo_on = mock.patch.object(transfer_view.config, "demo_allowed", return_value=True)
        demo_on.start()
        self.addCleanup(demo_on.stop)
        with db.session(self.engine, writing=True) as opened:
            made = {}
            for slug, email in (("avery", cameras.EMAIL), ("blair", "blair@example.com"), ("casey", "casey@example.com")):
                found = Person(name=f"{slug.title()} Example", slug=slug, email=email, originals_path=f"{slug}/originals", google_only_path=f"{slug}/google-only", created=1.0,
                               immich_user_id=demo.IMMICH_USERS[slug], immich_api_key_sealed=demo.DEMO_SEALED_KEY)
                opened.add(found)
                opened.flush()
                made[slug] = {"id": found.id}
            opened.merge(User(sub=cameras.EMAIL, email=cameras.EMAIL, email_verified=True))
        self.avery, self.blair, self.casey = made["avery"], made["blair"], made["casey"]
        patch = mock.patch.object(auth, "LOCAL_OWNER", Principal("session", cameras.EMAIL, cameras.EMAIL, "Avery", ()))
        patch.start()
        self.addCleanup(patch.stop)

    def ids(self, count=3):
        return [shot.asset.id for shot in demo.transfer_shots()[:count]]

    def test_a_demo_start_plans_the_demo_photos_without_immich(self):
        status, body = self.call("POST", "/api/transfer/transfers", {"recipient": self.blair["id"], "photos": self.ids()})
        self.assertEqual((status, body["planned"], body["refused"], body["transfer"]["counts"]["planned"]), (201, 3, 0, 3))

    def test_a_demo_start_of_a_photo_the_demo_library_does_not_have_is_refused_in_the_list(self):
        status, body = self.call("POST", "/api/transfer/transfers", {"recipient": self.blair["id"], "photos": [str(uuid.uuid4()), *self.ids(1)]})
        self.assertEqual((status, body["planned"], body["refused"]), (201, 1, 1))

    def test_a_demo_start_again_skips_what_is_already_planned(self):
        self.call("POST", "/api/transfer/transfers", {"recipient": self.blair["id"], "photos": self.ids()})
        status, body = self.call("POST", "/api/transfer/transfers", {"recipient": self.blair["id"], "photos": self.ids()})
        self.assertEqual((status, body["transfer"], body["skipped"]), (200, None, 3))

    def test_the_demo_receiver_whose_key_is_not_an_administrators_gets_the_prompt(self):
        status, body = self.call("POST", "/api/transfer/transfers", {"recipient": self.casey["id"], "photos": self.ids()})
        self.assertEqual((status, body["code"], body["error"]), (409, "not_admin", transfer_engine.NOT_ADMIN))
        with db.session(self.engine) as opened:
            self.assertEqual(opened.execute(select(func.count()).select_from(Transfer)).scalar_one(), 0)

    def test_the_seed_gives_a_running_and_a_finished_transfer_with_every_state(self):
        with db.session(self.engine, writing=True) as opened:
            people = {slug: opened.get(Person, found["id"]) for slug, found in (("avery", self.avery), ("blair", self.blair), ("casey", self.casey))}
            demo.seed_transfers(opened, people, 1_800_000_000.0)
        listed = self.call("GET", "/api/transfer/transfers")[1]["transfers"]
        self.assertEqual([(found["recipient"], found["state"]) for found in listed], [("Casey Example", "finished"), ("Blair Example", "active")])
        running = self.call("GET", f"/api/transfer/transfers/{listed[1]['id']}")[1]
        self.assertEqual({item["state"] for item in running["items"]}, {"planned", "verified", "trash_requested", "trashed", "refused"})
        self.assertEqual(running["transfer"]["counts"]["held"], 1)
        self.assertEqual(listed[0]["counts"]["trashed"], 4)


class DemoServerTests(unittest.TestCase):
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

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        status, _, reply = fetch(self.base, method, path, self.headers | ({"Origin": self.base} if method != "GET" else {}), data)
        return status, json.loads(reply) if reply and reply.startswith(b"{") else reply

    def recipients(self):
        return {found["name"]: found["id"] for found in self.call("GET", "/api/transfer/cameras")[1]["recipients"]}

    def test_the_seed_shows_a_running_and_a_finished_move_with_pictures(self):
        listed = self.call("GET", "/api/transfer/transfers")[1]["transfers"]
        self.assertEqual([(found["recipient"], found["state"]) for found in listed], [("Casey Example", "finished"), ("Blair Example", "active")])
        running = self.call("GET", f"/api/transfer/transfers/{listed[1]['id']}")[1]
        self.assertEqual({item["state"] for item in running["items"]}, {"planned", "verified", "trash_requested", "trashed", "refused"})
        status, picture = self.call("GET", f"/api/transfer/photos/{running['items'][0]['photo']}/thumb")
        self.assertEqual((status, picture[:2]), (200, b"\xff\xd8"))

    def test_a_start_then_a_reset_leaves_only_the_seeded_moves(self):
        wanted = [shot.asset.id for shot in demo.transfer_shots()[:3]]
        recipients = self.recipients()
        self.assertEqual(self.call("POST", "/api/transfer/transfers", {"recipient": recipients["Casey Example"], "photos": wanted})[1]["code"], "not_admin")
        status, started = self.call("POST", "/api/transfer/transfers", {"recipient": recipients["Blair Example"], "photos": wanted})
        self.assertEqual((status, started["planned"]), (201, 3))
        self.assertEqual(len(self.call("GET", "/api/transfer/transfers")[1]["transfers"]), 3)
        self.assertEqual(self.call("POST", "/api/demo/transfers", {"state": "seeded"}), (200, {"ok": True}))
        self.assertEqual(len(self.call("GET", "/api/transfer/transfers")[1]["transfers"]), 2)
        again = self.call("POST", "/api/transfer/transfers", {"recipient": recipients["Blair Example"], "photos": wanted})
        self.assertEqual((again[0], again[1]["planned"]), (201, 3))

    def test_a_demo_whole_camera_move_is_planned_at_once_hidden_cameras_reset_and_the_key_prompt_shows(self):
        recipients = self.recipients()
        cameras_ = self.call("GET", "/api/transfer/cameras")[1]["cameras"]
        big = next(found for found in cameras_ if found["label"] == "Example ProCam 7")
        grid = self.call("GET", f"/api/transfer/cameras/{big['id']}/photos")[1]
        self.assertEqual((len(grid["photos"]), grid["total"]), (50, 120))
        status, made = self.call("POST", f"/api/transfer/cameras/{big['id']}/move", {"recipient": recipients["Blair Example"], "since": "", "until": ""})
        self.assertEqual((status, made["state"], made["found"], made["transfer"]["counts"]["total"]), (201, "done", 120, 120))
        self.assertEqual(self.call("POST", f"/api/transfer/cameras/{big['id']}/hide")[1], {"hidden": True})
        self.assertEqual(len(self.call("GET", "/api/transfer/cameras")[1]["hidden"]), 1)
        small = next(found for found in cameras_ if found["label"] == "Example DemoPhone 2")
        stopped = self.call("POST", f"/api/transfer/cameras/{small['id']}/move", {"recipient": recipients["Casey Example"], "since": "", "until": ""})[1]
        self.assertEqual((stopped["state"], stopped["code"]), ("failed", "not_admin"))
        self.assertEqual(self.call("POST", "/api/demo/transfers", {"state": "seeded"}), (200, {"ok": True}))
        self.assertEqual(self.call("GET", "/api/transfer/cameras")[1]["hidden"], [])
        self.assertEqual(len(self.call("GET", "/api/transfer/transfers")[1]["transfers"]), 2)

    def test_a_reset_with_a_state_it_does_not_know_is_a_400(self):
        for body in ({}, {"state": "sideways"}):
            self.assertEqual(self.call("POST", "/api/demo/transfers", body)[0], 400)


class CountsTests(unittest.TestCase):
    def test_counts_cover_every_state_and_only_unfinished_items_with_a_reason_are_held(self):
        rows = [dataclasses.make_dataclass("Row", ["state", "reason"])(state, reason) for state, reason in
                (("planned", None), ("planned", "Immich could not be reached"), ("trashed", None), ("refused", "why"), ("verified", None))]
        found = transfer_view.counts_of(rows)
        self.assertEqual(found, {"planned": 2, "verified": 1, "trash_requested": 0, "trashed": 1, "refused": 1, "held": 1, "total": 5})


if __name__ == "__main__":
    unittest.main()
