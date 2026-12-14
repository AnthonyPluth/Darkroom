import unittest
import uuid
from unittest import mock

from sqlalchemy import delete, func, select, update

from darkroom.domain import backfill, backfill_decisions, exceptions, pixel_source
from darkroom.storage.models import (DuplicateRemoval, Event, Export, GoogleAccount, ImmichAsset, ManagedBackfillDecision, ManagedPixelSource,
                                     PixelCopy, RunRequest)
from tests.fakes.immich import FakeAsset, extract
from tests.standing_rules import asking
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import MOMENT, OWNER, PHONE, BackfillWorld, single_photo
from tests.test_backfill_actions import PHOTO, drained, immich_writes, row_of
from tests.test_managed_ingest import KEY, SECRET
from tests.test_run_now import request_of

NAMELESS = ("IMG_5001", "IMG_5003", "IMG_7001", "google-only", "originals")


def events_of(world):
    world.opened.expire_all()
    kinds = [kind for kind, _ in backfill_decisions.MORE_EVENTS.values()]
    return world.opened.execute(select(Event.type, Event.subject, Event.detail).where(Event.type.in_(kinds)).order_by(Event.id)).all()


def state(world, item_id):
    row = row_of(world, item_id)
    return row.outcome, row.reason


def counted(world, model):
    world.opened.expire_all()
    return world.opened.scalar(select(func.count()).select_from(model))


def owners_assets(world):
    return [asset for asset in world.fake.state.assets if asset.owner_id == OWNER]


def unusable_phone(test, change):
    world = BackfillWorld(test)
    world.original("jo", PHONE, world.scratch_jpeg("phone.jpg", colour=(30, 60, 90), **MOMENT))
    world.index_all()
    phone = world.item(f"jo/originals/{PHONE}")
    asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(phone), name="IMG_7001.JPG", **change)
    world.fake.add_asset(asset)
    world.opened.add(ImmichAsset(person_id=world.ids["jo"], asset_id=asset.id, kind="photo", status="stored", sha1=phone.sha1, original_item_id=phone.id, seen_at=NOW))
    world.opened.commit()
    with asking():
        world.backfill()
    test.assertEqual(state(world, phone.id), ("exception", "unusable"))
    return world, phone


def unrecorded_phone(test, in_immich):
    world = BackfillWorld.seeded_world(test)
    phone = world.item(f"jo/originals/{PHONE}")
    world.opened.execute(delete(ImmichAsset).where(ImmichAsset.original_item_id == phone.id))
    world.opened.commit()
    if not in_immich:
        world.fake.state.assets = [asset for asset in world.fake.state.assets if asset.name != "IMG_7001.JPG"]
    for asset in world.fake.state.assets:
        if asset.name == "IMG_7001.JPG":
            asset.exif = extract(asset.data, None)
    with asking():
        world.backfill()
    test.assertEqual(state(world, phone.id), ("exception", "not_in_immich"))
    return world, phone


def unfinished_photo(test, status):
    world, export = BackfillWorld.ran(test, single_photo, 1)
    world.opened.execute(update(Export).where(Export.id == export.id).values(status=status))
    world.opened.commit()
    world.backfill()
    item = world.google_only_item(PHOTO)
    test.assertEqual((state(world, item.id), world.uploads()), (("exception", "export_unfinished"), []))
    return world, item, export


def refused_pixels(test):
    world = BackfillWorld.seeded_world(test)
    phone = world.item(f"jo/originals/{PHONE}")
    removal = DuplicateRemoval(person_id=world.ids["jo"], kept_item_id=world.google_only_item(PHOTO).id, removed_item_id=phone.id, kept_path="jo/google-only/kept.jpg",
                               kept_sha1="b" * 40, removed_path=phone.path, removed_sha1=phone.sha1, removed_source="phone", rule="takeout_better", tier=2,
                               state="pending", created_at=NOW)
    world.opened.add(removal)
    world.opened.commit()
    with asking():
        world.backfill()
    test.assertEqual(state(world, phone.id), ("mapped", "pixel_refused"))
    return world, phone, removal


def unknown_account(test):
    world = BackfillWorld.seeded_world(test)
    with asking():
        world.backfill()
    item = world.google_only_item("IMG_5003.JPG")
    test.assertEqual(state(world, item.id), ("mapped", "no_source_account"))
    return world, item


class SendANewCopyTests(unittest.TestCase):
    def test_a_phone_original_whose_immich_copy_is_in_an_external_library_gets_one_new_copy_and_its_original_is_untouched(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        row_id = row_of(world, phone.id).id
        before, assets = world.library(), len(world.fake.state.assets)
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["send_new"])
        with no_leaks(self, KEY, SECRET, world.fake.url, *NAMELESS):
            _decision, run = backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)
            world.opened.commit()
            drained(world)
        self.assertEqual(request_of(world.opened, run.id), ("done", "backfill", "done"))
        self.assertEqual(state(world, phone.id), ("mapped", None))
        self.assertEqual((world.library(), len(world.fake.state.assets), len(world.uploads())), (before, assets + 1, 1))
        self.assertEqual([method for method, _ in immich_writes(world) if method != "POST"], [])
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        world.backfill(at=NOW + 400)
        self.assertEqual((len(world.fake.state.assets), len(world.uploads())), (assets + 1, 1))

    def test_a_phone_original_whose_immich_copy_is_offline_is_never_sent_twice(self):
        world, phone = unusable_phone(self, {"offline": True})
        row_id = row_of(world, phone.id).id
        before, assets = world.library(), len(world.fake.state.assets)
        backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual((world.library(), len(world.fake.state.assets)), (before, assets))
        self.assertEqual(len(owners_assets(world)), 1)

    def test_sending_a_new_copy_is_refused_twice_for_another_reason_or_while_a_run_is_open_and_records_nothing(self):
        world, phone = unusable_phone(self, {"library_id": str(uuid.uuid4())})
        row_id = row_of(world, phone.id).id
        for action in ("send_to_immich", "retry_pixels", "send_alone", "off_pixels"):
            with self.subTest(action=action), self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
                getattr(backfill_decisions, action)(world.opened, row_id, None, NOW + 200)
            world.opened.rollback()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
            backfill_decisions.source_account(world.opened, row_id, world.account, None, NOW + 200)
        world.opened.rollback()
        backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "checking this photo again"):
            backfill_decisions.send_new(world.opened, row_id, None, NOW + 210)
        world.opened.rollback()
        self.assertEqual((counted(world, ManagedBackfillDecision), counted(world, RunRequest)), (1, 1))
        self.assertEqual([(kind, subject) for kind, subject, _ in events_of(world)], [("backfill_send_new", f"backfill {row_id}")])

    def test_a_live_photo_half_is_not_offered_a_new_copy(self):
        world = BackfillWorld(self)
        still, _video = world.phone_live()
        still.offline = True
        world.backfill()
        self.assertEqual(world.report(), {"unusable": ["IMG_7002.JPG", "IMG_7002.MOV"]})
        for name in ("IMG_7002.JPG", "IMG_7002.MOV"):
            with self.subTest(name=name):
                row_id = row_of(world, world.item(f"jo/originals/immich/2024/{name}").id).id
                self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
                with self.assertRaisesRegex(backfill_decisions.Conflict, "single photo"):
                    backfill_decisions.send_new(world.opened, row_id, None, NOW + 200)
                world.opened.rollback()
        self.assertEqual(counted(world, ManagedBackfillDecision), 0)


class SendItToImmichTests(unittest.TestCase):
    def test_a_phone_original_immich_lacks_is_sent_once_and_its_pixel_copy_moves_to_the_new_original(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        row_id = row_of(world, phone.id).id
        before = world.library()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["send_to_immich"])
        with no_leaks(self, KEY, SECRET, world.fake.url, *NAMELESS):
            _decision, run = backfill_decisions.send_to_immich(world.opened, row_id, None, NOW + 200)
            world.opened.commit()
            drained(world)
        self.assertEqual(request_of(world.opened, run.id), ("done", "backfill", "done"))
        self.assertEqual(state(world, phone.id), ("mapped", None))
        sent = [asset for asset in owners_assets(world) if asset.data == world.data(phone)]
        self.assertEqual((len(sent), world.library()), (1, before))
        copy = world.opened.scalars(select(PixelCopy.id).where(PixelCopy.item_id == phone.id)).one()
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedPixelSource).where(ManagedPixelSource.copy_id == copy)), 1)

    def test_a_phone_original_immich_already_holds_is_mapped_to_that_copy_without_a_second_one(self):
        world, phone = unrecorded_phone(self, in_immich=True)
        row_id = row_of(world, phone.id).id
        assets = len(world.fake.state.assets)
        backfill_decisions.send_to_immich(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual(state(world, phone.id), ("mapped", None))
        self.assertEqual(len(world.fake.state.assets), assets)
        self.assertEqual(len([asset for asset in world.fake.state.assets if asset.data == world.data(phone)]), 1)


class ExportUnfinishedTests(unittest.TestCase):
    def test_a_photo_of_an_expired_export_is_sent_alone_once_and_the_export_stays_expired(self):
        world, item, export = unfinished_photo(self, "expired")
        row_id = row_of(world, item.id).id
        before = world.library()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["send_alone"])
        with no_leaks(self, KEY, SECRET, world.fake.url, *NAMELESS):
            _decision, run = backfill_decisions.send_alone(world.opened, row_id, None, NOW + 200)
            world.opened.commit()
            drained(world)
        self.assertEqual(request_of(world.opened, run.id), ("done", "backfill", "done"))
        self.assertEqual((state(world, item.id), len(world.uploads()), world.library()), (("mapped", None), 1, before))
        self.assertEqual(world.opened.get(Export, export.id).status, "expired")
        world.backfill(at=NOW + 400)
        self.assertEqual(len(world.uploads()), 1)

    def test_a_failed_export_offers_its_import_again_and_refuses_a_send_alone(self):
        world, item, _export = unfinished_photo(self, "failed")
        row_id = row_of(world, item.id).id
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["retry_import"])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "retry the export's import"):
            backfill_decisions.send_alone(world.opened, row_id, None, NOW + 200)
        world.opened.rollback()
        self.assertEqual((counted(world, ManagedBackfillDecision), counted(world, RunRequest), events_of(world)), (0, 0, []))

    def test_sending_alone_twice_is_refused_and_a_chosen_photo_offers_check_again_until_it_is_sent(self):
        world, item, _export = unfinished_photo(self, "expired")
        row_id = row_of(world, item.id).id
        _decision, run = backfill_decisions.send_alone(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "checking this photo again"):
            backfill_decisions.send_alone(world.opened, row_id, None, NOW + 210)
        world.opened.rollback()
        world.opened.delete(world.opened.get(RunRequest, run.id))
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["check_again"])
        with self.assertRaisesRegex(backfill_decisions.Conflict, "already chose"):
            backfill_decisions.send_alone(world.opened, row_id, None, NOW + 220)


class PixelCopiesTests(unittest.TestCase):
    def test_retrying_the_pixel_copies_moves_them_once_the_refusal_is_gone_without_another_upload(self):
        world, phone, removal = refused_pixels(self)
        row_id = row_of(world, phone.id).id
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), [])
        removal.state, removal.reason = "refused", "the records changed"
        world.opened.commit()
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["retry_pixels", "check_again"])
        uploads, assets, before = len(world.uploads()), len(world.fake.state.assets), world.library()
        with no_leaks(self, KEY, SECRET, world.fake.url, *NAMELESS):
            _decision, run = backfill_decisions.retry_pixels(world.opened, row_id, None, NOW + 200)
            world.opened.commit()
            drained(world)
        self.assertEqual(request_of(world.opened, run.id), ("done", "backfill", "done"))
        self.assertEqual(state(world, phone.id), ("mapped", None))
        self.assertEqual(counted(world, ManagedPixelSource), 1)
        self.assertEqual((len(world.uploads()), len(world.fake.state.assets), world.library()), (uploads, assets, before))

    def test_a_retry_that_is_still_refused_keeps_the_photo_listed(self):
        world, phone, removal = refused_pixels(self)
        row_id = row_of(world, phone.id).id
        removal.state, removal.reason = "refused", "the records changed"
        world.opened.commit()
        _decision, run = backfill_decisions.retry_pixels(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        with mock.patch.object(backfill, "pixels", return_value="pixel_refused"):
            drained(world)
        self.assertEqual(request_of(world.opened, run.id), ("done", "backfill", "unchanged"))
        self.assertEqual((state(world, phone.id), counted(world, ManagedPixelSource)), (("mapped", "pixel_refused"), 0))
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["retry_pixels", "check_again"])


class SourceAccountTests(unittest.TestCase):
    def test_choosing_the_account_finishes_the_photo_and_keeps_it_off_that_accounts_pixels(self):
        world, item = unknown_account(self)
        row = row_of(world, item.id)
        row_id, version_id = row.id, row.version_id
        self.assertEqual(backfill_decisions.more_offers(world.opened, row_id), ["source_account", "off_pixels"])
        self.assertEqual(backfill_decisions.account_choices(world.opened, world.ids["jo"]), [{"id": world.account, "email": "family@x.test"}])
        self.assertFalse(pixel_source.returns_home(world.opened, version_id, world.account))
        before, assets, uploads = world.library(), len(world.fake.state.assets), len(world.uploads())
        with no_leaks(self, KEY, SECRET, world.fake.url, *NAMELESS):
            _decision, run = backfill_decisions.source_account(world.opened, row_id, world.account, None, NOW + 200)
            world.opened.commit()
            drained(world)
        self.assertEqual(request_of(world.opened, run.id), ("done", "backfill", "done"))
        self.assertEqual(state(world, item.id), ("mapped", None))
        self.assertTrue(pixel_source.returns_home(world.opened, version_id, world.account))
        self.assertEqual((world.library(), len(world.fake.state.assets), len(world.uploads())), (before, assets, uploads))
        decision = world.opened.scalars(select(ManagedBackfillDecision)).one()
        self.assertEqual((decision.action, decision.account_id), ("source_account", world.account))

    def test_an_account_that_does_not_serve_the_person_is_refused_and_records_nothing(self):
        world, item = unknown_account(self)
        row_id = row_of(world, item.id).id
        other = GoogleAccount(email="other@x.test", default_person_id=world.ids["sam"], created=1.0)
        world.opened.add(other)
        world.opened.commit()
        for account in (other.id, 999_999):
            with self.subTest(account=account), self.assertRaisesRegex(backfill_decisions.Conflict, "doesn't serve this person"):
                backfill_decisions.source_account(world.opened, row_id, account, None, NOW + 200)
            world.opened.rollback()
        self.assertEqual((counted(world, ManagedBackfillDecision), counted(world, RunRequest), events_of(world)), (0, 0, []))

    def test_leaving_it_off_the_pixels_finishes_it_at_once_without_a_run_and_no_later_run_moves_its_copies(self):
        world, item = unknown_account(self)
        row_id = row_of(world, item.id).id
        before = world.library()
        backfill_decisions.off_pixels(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        self.assertEqual((state(world, item.id), counted(world, RunRequest)), (("mapped", None), 0))
        detail = exceptions.backfill_detail(world.opened, row_id, NOW + 210)
        self.assertEqual((detail["state"], detail["wrong"], detail["actions"]), ("finished", backfill_decisions.OFF_TEXT, []))
        with self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
            backfill_decisions.off_pixels(world.opened, row_id, None, NOW + 220)
        world.opened.rollback()
        world.backfill(at=NOW + 400)
        self.assertEqual((state(world, item.id), world.library()), (("mapped", None), before))
        self.assertEqual([kind for kind, _, _ in events_of(world)], ["backfill_off_pixels"])


class EventTextTests(unittest.TestCase):
    def test_every_new_event_is_fixed_text_that_names_no_file(self):
        for kind, text in backfill_decisions.MORE_EVENTS.values():
            with self.subTest(kind=kind):
                self.assertTrue(kind.startswith("backfill_"))
                for word in ("IMG_", ".JPG", ".HEIC", "{", "/"):
                    self.assertNotIn(word, text)

    def test_the_decisions_offered_by_reason_are_the_ones_the_design_lists(self):
        self.assertEqual(backfill_decisions.MORE_FOR, {"send_new": "unusable", "send_to_immich": "not_in_immich", "source_account": "no_source_account",
                                                       "off_pixels": "no_source_account", "retry_pixels": "pixel_refused", "send_alone": "export_unfinished"})
        self.assertEqual(set(backfill_decisions.MORE_FOR), set(backfill_decisions.MORE_EVENTS))
        self.assertTrue(set(backfill_decisions.MORE_FOR) <= set(backfill.OWNER_ALONE) | {"send_new", "send_to_immich", "source_account", "off_pixels", "retry_pixels"})


if __name__ == "__main__":
    unittest.main()
