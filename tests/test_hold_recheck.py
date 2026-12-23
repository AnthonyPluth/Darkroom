import json
import unittest
import uuid
from unittest import mock

from sqlalchemy import func, select, update

from darkroom.domain import backfill, events, exceptions, hold_automatic, hold_resolutions, holds, managed_ingest, managed_metadata
from darkroom.domain.ingest import finish_export, hold_readback
from darkroom.storage.models import Event, ManagedBackfillItem, ManagedCompound, ManagedHoldResolution, ManagedImportReceipt, Transfer, TransferItem
from tests.fakes.immich import FakeAsset, extract
from tests.fixtures.media import TINY_VIDEO
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import BackfillWorld, live_only, single_photo
from tests.test_hold_automatic import Duplicates
from tests.test_managed_ingest import KEY, OWNER, SECRET

UNAVAILABLE = json.dumps({"kind": "unavailable"})
READS = ("GET",)


def shows_everything(asset, receipt):
    asset.exif = extract(asset.data, managed_metadata.sidecar_source(managed_metadata.intended_of(receipt.expected_metadata)).reader.read())


def needing_you(world):
    items = exceptions.everything()
    return sorted((kind, str(found)) for kind, found in world.opened.execute(select(items.c.kind, items.c.type).where(items.c.state == "needs_you")).all())


def transferred_away(world, receipt):
    made = Transfer(source_person_id=world.ids["jo"], target_person_id=world.ids["sam"], state="finished", created_at=NOW, updated_at=NOW)
    world.opened.add(made)
    world.opened.flush()
    world.opened.add(TransferItem(transfer_id=made.id, source_person_id=world.ids["jo"], source_asset_id=receipt.asset_id, source_sha1=receipt.source_sha1,
                                  state="trashed", trash_requested_at=NOW, trashed_at=NOW, created_at=NOW, updated_at=NOW))
    world.opened.commit()


class Rechecks(Duplicates):
    def rechecks(self, world):
        return self.events(world, hold_automatic.RECHECKED_EVENT)

    def seen(self, world):
        return [row[:2] + row[3:] for row in self.rows(world)]

    def decided_before(self, world, receipt, action, at, by=None, hold="not_enriched"):
        offset = -300 if action == "record_offset" else None
        world.opened.add(ManagedHoldResolution(receipt_id=receipt.id, hold=hold, action=action, offset_minutes=offset, state="superseded", result="still_unusable",
                                               decided_by_person_id=by, decided_at=at, applied_at=at + 1))
        if by is None and action in hold_automatic.DECISIONS:
            events.record(world.opened, at, hold_automatic.RECORDED_EVENT, f"receipt {receipt.id}", hold_automatic.RECORDED_TEXT)
        world.opened.commit()

    def still_of_a_live_photo(self, *earlier, outcome="duplicate"):
        world, export, asset, receipt = self.held()
        video = FakeAsset(str(uuid.uuid4()), OWNER, TINY_VIDEO.read_bytes(), name="IMG_1.MOV", kind="VIDEO", visibility="hidden")
        world.fake.add_asset(video)
        asset.live_video_id = video.id
        for number, (action, by) in enumerate(earlier):
            self.decided_before(world, receipt, action, NOW + 10 + number * 10, by, "unusable" if action == "recheck" else "not_enriched")
        world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="unusable", hold_facts=UNAVAILABLE, upload_outcome=outcome))
        world.opened.commit()
        return world, export, asset, self.receipt(world)


class UnavailableSingleTests(Rechecks, unittest.TestCase):
    def test_a_single_photo_whose_immich_copy_is_a_live_photos_still_is_accepted_by_the_automatic_decision(self):
        world, export, asset, _receipt = self.held()
        asset.live_video_id = str(uuid.uuid4())
        self.tick(world)
        self.assertEqual((self.receipt(world).state, self.receipt(world).metadata_hold), ("committed", None))
        self.assertEqual([row[1:5] for row in self.rows(world)], [("record_offset", -300, "applied", "cleared")])
        self.assertEqual((self.rechecks(world), self.immich_writes(world)), ([], []))
        self.assertIsNotNone(world.alert(f"managed:held:{export.id}").closed)

    def test_a_held_single_that_immich_now_shows_as_sent_is_checked_once_without_a_person_and_commits(self):
        for earlier in ((), (("accept", None),), (("record_offset", None),), (("accept", None), ("recheck", None)), (("accept", None), ("recheck", 1))):
            with self.subTest(earlier=earlier):
                world, export, asset, receipt = self.still_of_a_live_photo(*earlier)
                shows_everything(asset, receipt)
                before, link = world.files(), asset.live_video_id
                requests = self.tick(world)
                requests += self.tick(world, NOW + 240)
                committed = self.receipt(world)
                self.assertEqual((committed.state, committed.metadata_hold, committed.hold_facts, committed.asset_id), ("committed", None, None, asset.id))
                self.assertEqual(self.seen(world)[len(earlier):], [("unusable", "recheck", "applied", "rechecked", None)])
                self.assertEqual(self.rechecks(world), [(f"receipt {receipt.id}", "unusable recheck")])
                self.assertEqual({method for method, _ in requests}, set(READS))
                self.assertEqual((asset.live_video_id, world.files(), holds.listing(world.opened, None, None, None, NOW)), (link, before, ([], 0)))
                self.assertIsNotNone(world.alert(f"managed:held:{export.id}").closed)

    def test_a_held_single_that_still_differs_is_then_accepted_though_an_earlier_automatic_decision_ended_unusable(self):
        for outcome, hold, action in (("duplicate", "not_enriched", "record_offset"), ("created", "not_settled", "accept")):
            for earlier in ((), (("accept", None),), (("record_offset", None), ("recheck", None))):
                with self.subTest(outcome=outcome, earlier=earlier):
                    world, _export, _asset, receipt = self.still_of_a_live_photo(*earlier, outcome=outcome)
                    requests = self.tick(world)
                    self.assertEqual(self.seen(world)[len(earlier):], [("unusable", "recheck", "superseded", "still_differs", None), (hold, action, "recorded", None, None)])
                    requests += self.tick(world, NOW + 240)
                    self.assertEqual((self.receipt(world).state, self.seen(world)[-1]), ("committed", (hold, action, "applied", "cleared", None)))
                    self.assertEqual((len(self.rechecks(world)), len(self.rows(world))), (1, len(earlier) + 2))
                    self.assertEqual({method for method, _ in requests}, set(READS))
                    self.assertEqual(self.gaps_of(world), [receipt.id])

    def gaps_of(self, world):
        return [int(subject.removeprefix("receipt ")) for subject, _ in self.events(world, hold_readback.GAP_EVENT)]

    def test_an_accept_after_the_recheck_that_ends_unusable_again_stays_held_and_nothing_more_is_recorded(self):
        world, _export, asset, _receipt = self.still_of_a_live_photo(("accept", None))
        self.tick(world)
        self.assertEqual(self.seen(world)[-1], ("not_enriched", "record_offset", "recorded", None, None))
        asset.kind = "VIDEO"
        self.tick(world, NOW + 240)
        self.assertEqual((self.receipt(world).metadata_hold, self.receipt(world).hold_facts), ("unusable", UNAVAILABLE))
        rows, sent = self.rows(world), len(world.fake.requests())
        self.assertEqual([row[4] for row in rows], ["still_unusable", "still_differs", "still_unusable"])
        asset.kind = "IMAGE"
        for number in range(4):
            self.tick(world, NOW + 360 + number * 120)
        self.assertEqual((self.rows(world), len(self.rechecks(world)), len(world.fake.requests())), (rows, 1, sent))
        self.assertEqual([row["hold"] for row in holds.listing(world.opened, None, None, None, NOW)[0]], ["unusable"])
        hold_resolutions.resolve(world.opened, self.receipt(world).id, "recheck", None, None, 1, NOW + 900)
        world.opened.commit()
        self.tick(world, NOW + 960)
        self.assertEqual((self.receipt(world).metadata_hold, hold_automatic.due(world.opened), self.rows(world)[-1][1:]),
                         ("not_enriched", [], ("recheck", None, "superseded", "still_differs", 1)))

    def test_a_copy_that_is_of_another_kind_is_checked_once_and_stays_held(self):
        world, _export, asset, receipt = self.still_of_a_live_photo()
        asset.live_video_id, asset.kind = None, "VIDEO"
        for number in range(3):
            self.tick(world, NOW + 120 + number * 120)
        self.assertEqual((self.receipt(world).metadata_hold, self.receipt(world).hold_facts), ("unusable", UNAVAILABLE))
        self.assertEqual((self.seen(world), len(self.rechecks(world))), ([("unusable", "recheck", "superseded", "still_unusable", None)], 1))
        self.assertEqual((hold_automatic.rechecks_due(world.opened), hold_automatic.recheck_one(world.opened, receipt.id, NOW + 900)), ([], 0))

    def test_every_other_refusal_of_immichs_copy_is_left_for_a_person_with_no_recheck(self):
        for kind in ("other_bytes", "offline", "external", "other_owner", "not_visible"):
            with self.subTest(kind):
                world, _export, _asset, _receipt = self.still_of_a_live_photo(("accept", None))
                facts = json.dumps({"kind": kind})
                world.opened.execute(update(ManagedImportReceipt).values(hold_facts=facts))
                world.opened.commit()
                self.assertEqual(hold_automatic.rechecks_due(world.opened), [])
                self.tick(world)
                self.assertEqual((self.receipt(world).hold_facts, len(self.rows(world)), self.rechecks(world)), (facts, 1, []))

    def test_facts_that_name_no_kind_and_receipts_that_are_no_single_photo_are_left_alone(self):
        for name, values in (("no facts", {"hold_facts": None}), ("facts that can't be read", {"hold_facts": "{"}), ("a transfer", {"resource_key": "transfer:1", "compound_key": "transfer:1"}),
                             ("a member of a compound", {"compound_key": "live:1"}), ("a snapshot that can't be read", {"expected_metadata": "{}"})):
            with self.subTest(name):
                world, _export, _asset, _receipt = self.still_of_a_live_photo()
                world.opened.execute(update(ManagedImportReceipt).values(**values))
                world.opened.commit()
                self.assertEqual((hold_automatic.rechecks_due(world.opened), hold_automatic.record(world.opened, NOW + 70), self.rows(world)), ([], 0, []))

    def test_a_photo_transferred_to_another_person_is_left_alone(self):
        world, _export, _asset, receipt = self.still_of_a_live_photo()
        self.assertEqual(hold_automatic.rechecks_due(world.opened), [receipt.id])
        transferred_away(world, receipt)
        self.assertEqual((self.tick(world), self.rows(world), self.rechecks(world)), ([], [], []))

    def test_a_persons_open_decision_wins_and_one_recorded_meanwhile_too(self):
        for action in ("skip", "recheck"):
            with self.subTest(action):
                world, _export, _asset, receipt = self.still_of_a_live_photo()
                hold_resolutions.resolve(world.opened, receipt.id, action, None, None, 1, NOW + 50)
                world.opened.commit()
                self.assertEqual((hold_automatic.rechecks_due(world.opened), hold_automatic.record(world.opened, NOW + 70)), ([], 0))
                self.assertEqual(([row[1:] for row in self.rows(world)], self.rechecks(world)), ([(action, None, "recorded", None, 1)], []))
        world, _export, _asset, receipt = self.still_of_a_live_photo()
        listed = hold_automatic.rechecks_due

        def then_resolved(opened, only=None):
            found = listed(opened, only)
            if only is None:
                hold_resolutions.resolve(world.opened, receipt.id, "skip", None, None, 1, NOW + 60)
                world.opened.commit()
            return found

        with mock.patch.object(hold_automatic, "rechecks_due", then_resolved):
            self.assertEqual(hold_automatic.record(world.opened, NOW + 70), 0)
        self.assertEqual(([row[1] for row in self.rows(world)], self.rechecks(world)), (["skip"], []))

    def test_a_persons_own_accept_that_ended_unusable_or_was_taken_back_still_keeps_the_automatic_one_away(self):
        for name in ("ended unusable", "taken back"):
            with self.subTest(name):
                world, _export, _asset, receipt = self.still_of_a_live_photo()
                self.decided_before(world, receipt, "accept", NOW + 10, by=1)
                if name == "taken back":
                    world.opened.execute(update(ManagedHoldResolution).values(state="undone", result=None, applied_at=None, undone_at=NOW + 20))
                    world.opened.commit()
                self.tick(world)
                self.tick(world, NOW + 240)
                self.assertEqual((self.receipt(world).metadata_hold, [row[1] for row in self.rows(world)]), ("not_enriched", ["accept", "recheck"]))
                self.assertEqual(json.loads(self.receipt(world).hold_facts)["differs"], ["capture_time", "offset"])

    def test_an_earlier_automatic_accept_keeps_blocking_when_only_a_person_asked_for_the_check(self):
        world, _export, _asset, receipt = self.still_of_a_live_photo(("accept", None))
        world.opened.execute(update(ManagedImportReceipt).values(hold_facts=json.dumps({"kind": "offline"})))
        hold_resolutions.resolve(world.opened, receipt.id, "recheck", None, None, 1, NOW + 50)
        world.opened.commit()
        self.tick(world)
        self.tick(world, NOW + 240)
        self.assertEqual((self.receipt(world).metadata_hold, [row[1] for row in self.rows(world)], self.rechecks(world)), ("not_enriched", ["accept", "recheck"], []))

    def test_an_immich_that_is_down_leaves_one_open_check_that_finishes_once_it_answers(self):
        world, _export, asset, receipt = self.still_of_a_live_photo()
        shows_everything(asset, receipt)
        world.fake.state.mode = "down"
        self.tick(world)
        self.tick(world, NOW + 240)
        self.assertEqual((self.seen(world), len(self.rechecks(world))), ([("unusable", "recheck", "recorded", None, None)], 1))
        world.fake.state.mode = "ok"
        self.tick(world, NOW + 360)
        self.assertEqual((self.receipt(world).state, len(self.rechecks(world))), ("committed", 1))


class NotSettledWithoutFactsTests(Rechecks, unittest.TestCase):
    def test_a_photo_held_for_a_day_with_nothing_noted_is_checked_once_and_its_differences_noted_or_cleared(self):
        for facts in (None, "{", json.dumps({"kind": "x"}), json.dumps({"differs": []}), json.dumps({"differs": "offset"}), json.dumps({"differs": [1]})):
            for matches in (True, False):
                with self.subTest(facts=facts, matches=matches):
                    world, _export, asset, receipt = self.held()
                    if matches:
                        shows_everything(asset, receipt)
                    world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="not_settled", upload_outcome="created", hold_facts=facts))
                    world.opened.commit()
                    requests = self.tick(world)
                    requests += self.tick(world, NOW + 240)
                    ended = ([("not_settled", "recheck", "applied", "rechecked", None)] if matches else
                             [("not_settled", "recheck", "superseded", "still_differs", None), ("not_settled", "accept", "applied", "cleared", None)])
                    self.assertEqual((self.receipt(world).state, self.seen(world)), ("committed", ended))
                    self.assertEqual(self.rechecks(world), [(f"receipt {receipt.id}", "not_settled recheck")])
                    self.assertEqual({method for method, _ in requests}, set(READS))

    def test_a_hold_that_says_what_differs_is_never_checked_again_without_a_person(self):
        world, _export, _asset, receipt = self.held()
        facts = json.dumps(json.loads(receipt.hold_facts) | {"differs": ["kind"]})
        world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="not_settled", hold_facts=facts))
        world.opened.commit()
        self.assertEqual((self.tick(world), self.rows(world), self.receipt(world).hold_facts), ([], [], facts))

    def test_metadata_immich_still_has_not_read_out_ends_the_one_check_and_keeps_the_hold(self):
        world, _export, asset, _receipt = self.held()
        world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="not_settled", hold_facts=None))
        world.opened.commit()
        extracted = managed_metadata.immich.ManagedReader.extracted
        with mock.patch.object(managed_metadata.immich.ManagedReader, "extracted", lambda reader, asset_id: (extracted(reader, asset_id)[0], None)):
            for number in range(12):
                self.tick(world, NOW + 120 + number * 7200)
        self.assertEqual((self.seen(world), len(self.rechecks(world))), ([("not_settled", "recheck", "superseded", "still_differs", None)], 1))
        self.assertEqual((self.receipt(world).metadata_hold, self.receipt(world).hold_facts, asset.trashed), ("not_settled", None, False))


class BackfillPairs(unittest.TestCase):
    def tick(self, world, at):
        start = len(world.fake.requests())
        with mock.patch.object(hold_readback.time, "sleep"), no_leaks(self, KEY, SECRET, "IMG_3001", world.fake.url):
            finish_export.finish_ready(world.opened, world.settings, at, world.tools)
        world.opened.expire_all()
        self.assertEqual({method for method, _ in world.fake.requests()[start:]} - set(READS), set())

    def pair(self, held, changed=None):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        with mock.patch.object(managed_metadata, "problem", side_effect=self.refusing(held)):
            world.backfill()
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.metadata_hold.is_not(None))
                             .values(metadata_hold="mismatch", hold_facts=None, bytes_verified_at=NOW - managed_ingest.SETTLE_SECONDS))
        world.opened.commit()
        with mock.patch.object(managed_metadata, "problem", side_effect=self.refusing(held)), mock.patch.object(managed_metadata, "differences", return_value="{}"):
            world.backfill(at=NOW + 110)
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.metadata_hold.is_not(None)).values(hold_facts=None))
        world.opened.commit()
        self.assertEqual(world.report(), {"not_settled": ["IMG_3001.HEIC", "IMG_3001.MOV"]})
        self.assertEqual(set(world.opened.scalars(select(ManagedBackfillItem.receipt_id))), {None})
        self.assertEqual([receipt.hold_facts for receipt in self.held_receipts(world)], [None])
        self.assertEqual(needing_you(world), [("backfill", "backfill_not_settled"), ("hold", "not_settled")])
        if changed is not None:
            asset, = (asset for asset in world.fake.state.assets if asset.id == self.held_receipts(world)[0].asset_id)
            asset.exif = asset.exif | changed
        return world

    def refusing(self, held):
        real = managed_metadata.problem
        return lambda intended, asset, seen, video_id: "mismatch" if intended.role == held else real(intended, asset, seen, video_id)

    def held_receipts(self, world):
        world.opened.expire_all()
        return list(world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.metadata_hold.is_not(None))))

    def rows(self, world):
        world.opened.expire_all()
        return [(row.hold, row.action, row.state, row.result) for row in world.opened.scalars(select(ManagedHoldResolution).order_by(ManagedHoldResolution.id))]

    def rechecks(self, world):
        return world.opened.scalar(select(func.count()).select_from(Event).where(Event.type == hold_automatic.RECHECKED_EVENT))

    def assert_mapped(self, world, uploads):
        world.opened.expire_all()
        self.assertEqual((world.report(), needing_you(world), self.held_receipts(world)), ({}, [], []))
        self.assertEqual({row.outcome for row in world.opened.scalars(select(ManagedBackfillItem))}, {"mapped"})
        self.assertEqual({row.state for row in world.opened.scalars(select(ManagedImportReceipt))}, {"committed"})
        self.assertIsNotNone(world.opened.scalars(select(ManagedCompound)).one().committed_at)
        self.assertEqual((len(world.uploads()), self.rechecks(world)), (uploads, 1))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])


class BackfillPairTests(BackfillPairs):
    def test_a_still_that_immich_now_shows_as_sent_commits_its_live_photo_and_both_photos_leave_the_list_at_once(self):
        world = self.pair("live_still")
        before = world.library()
        self.tick(world, NOW + 200)
        self.assertEqual(self.rows(world), [("not_settled", "recheck", "applied", "rechecked")])
        self.assertEqual({row.state for row in world.opened.scalars(select(ManagedImportReceipt))}, {"committed"})
        self.assertEqual((world.report(), needing_you(world)), ({"pending": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, []))
        world.backfill(at=NOW + 300)
        self.assert_mapped(world, 2)
        self.assertEqual(world.library(), before)

    def test_a_still_that_still_differs_is_accepted_and_its_live_photo_commits(self):
        world = self.pair("live_still", changed={"description": "written in Immich since"})
        self.tick(world, NOW + 200)
        self.assertEqual(self.rows(world), [("not_settled", "recheck", "superseded", "still_differs"), ("not_settled", "accept", "recorded", None)])
        self.tick(world, NOW + 300)
        self.assertEqual(needing_you(world), [])
        world.backfill(at=NOW + 400)
        self.assert_mapped(world, 2)

    def test_a_still_whose_place_differs_from_the_one_sent_stays_held_with_what_differs_noted(self):
        world = self.pair("live_still", changed={"latitude": 1.5, "longitude": 2.5})
        for number in range(3):
            self.tick(world, NOW + 200 + number * 7200)
            world.backfill(at=NOW + 300 + number * 7200)
        self.assertEqual((self.rows(world), self.rechecks(world)), ([("not_settled", "recheck", "superseded", "still_differs")], 1))
        self.assertEqual([(receipt.metadata_hold, json.loads(receipt.hold_facts)["differs"]) for receipt in self.held_receipts(world)], [("not_settled", ["place"])])
        self.assertEqual(needing_you(world), [("backfill", "backfill_not_settled"), ("hold", "not_settled")])

    def test_a_backfill_single_whose_copy_is_a_live_photos_still_is_checked_once_and_mapped_by_the_next_run(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(item), name="IMG_5001.JPG", exif=world.extracted(item) | {"description": "written in Immich since"})
        world.fake.add_asset(asset)
        with mock.patch.object(hold_automatic, "on_finding", return_value=0):
            world.backfill()
        asset.live_video_id = str(uuid.uuid4())
        world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="unusable", hold_facts=UNAVAILABLE))
        world.opened.execute(update(ManagedBackfillItem).values(reason="unusable"))
        world.opened.commit()
        self.assertEqual(needing_you(world), [("hold", "unusable")])
        for at in (NOW + 200, NOW + 300):
            self.tick(world, at)
        self.assertEqual(needing_you(world), [])
        self.assertEqual(world.backfill(at=NOW + 400).mapped, 1)
        self.assertEqual((world.report(), needing_you(world), world.uploads(), self.rechecks(world)), ({}, [], [], 1))
        self.assertEqual([row[1:] for row in self.rows(world)], [("recheck", "superseded", "still_differs"), ("accept", "applied", "cleared")])

    def test_a_video_that_immich_now_shows_as_sent_lets_the_next_run_send_its_still(self):
        world = self.pair("live_video")
        self.assertEqual(len(world.uploads()), 1)
        self.tick(world, NOW + 200)
        self.assertEqual((world.report(), needing_you(world)), ({"pending": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, []))
        world.backfill(at=NOW + 300)
        self.assert_mapped(world, 2)

    def test_a_still_with_no_link_or_a_link_immich_does_not_show_ends_held_as_unavailable_and_is_not_checked_again(self):
        for link, cause in ((None, "still_not_linked"), (str(uuid.uuid4()), "linked_video_unusable")):
            with self.subTest(link=link):
                world = self.pair("live_still")
                still, = (asset for asset in world.fake.state.assets if asset.kind == "IMAGE")
                still.live_video_id = link
                self.tick(world, NOW + 200)
                rows, sent = self.rows(world), len(world.fake.requests())
                self.assertEqual(rows, [("not_settled", "recheck", "superseded", "still_unusable")])
                receipt, = self.held_receipts(world)
                self.assertEqual((receipt.metadata_hold, json.loads(receipt.hold_facts), receipt.state), ("unusable", {"kind": "unavailable", "link": cause}, "bytes_verified"))
                for number in range(4):
                    self.tick(world, NOW + 300 + number * 7200)
                    world.backfill(at=NOW + 400 + number * 7200)
                self.assertEqual((self.rows(world), len(world.fake.requests()), self.rechecks(world)), (rows, sent, 1))
                self.assertEqual(world.report(), {"unusable": ["IMG_3001.HEIC"], "not_settled": ["IMG_3001.MOV"]})
                self.assertEqual((needing_you(world), len(world.uploads()), still.live_video_id),
                                 ([("backfill", "backfill_not_settled"), ("hold", "unusable")], 2, link))

    def test_a_still_whose_video_can_no_longer_be_used_holds_the_video_and_stops_asking_immich(self):
        for change, hold in (({"offline": True}, "unusable"), ({"trashed": True}, "declined")):
            with self.subTest(hold):
                world = self.pair("live_still")
                video, = (asset for asset in world.fake.state.assets if asset.kind == "VIDEO")
                for name, value in change.items():
                    setattr(video, name, value)
                self.tick(world, NOW + 200)
                rows, sent = self.rows(world), len(world.fake.requests())
                self.assertEqual(rows, [("not_settled", "recheck", "superseded", "still_unusable")])
                self.assertEqual([(receipt.asset_id, receipt.metadata_hold) for receipt in self.held_receipts(world)], [(video.id, hold)])
                for number in range(4):
                    self.tick(world, NOW + 300 + number * 7200)
                self.assertEqual((self.rows(world), len(world.fake.requests())), (rows, sent))
                if hold == "unusable":
                    video.offline = False
                    hold_resolutions.resolve(world.opened, self.held_receipts(world)[0].id, "recheck", None, None, 1, NOW + 40000)
                    world.opened.commit()
                    self.tick(world, NOW + 40010)
                    world.backfill(at=NOW + 40020)
                    self.assert_mapped(world, 2)

    def test_a_half_is_not_checked_while_the_persons_backfill_is_off_and_is_once_it_is_on_again(self):
        world = self.pair("live_still")
        world.jo().managed_backfill = None
        world.opened.commit()
        self.tick(world, NOW + 200)
        self.assertEqual(self.rows(world), [("not_settled", "recheck", "recorded", None)])
        world.jo().managed_backfill = backfill.ON
        world.opened.commit()
        self.tick(world, NOW + 200 + 7200)
        world.backfill(at=NOW + 300 + 7200)
        self.assert_mapped(world, 2)


if __name__ == "__main__":
    unittest.main()
