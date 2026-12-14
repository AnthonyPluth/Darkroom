import json
import unittest
from unittest import mock

from sqlalchemy import delete, select, update

from darkroom.domain import accounts, backfill, backfill_decisions, exceptions, hold_resolutions, pixel_source
from darkroom.domain.ingest import finish_export
from darkroom.storage.models import (Event, Export, GoogleAccount, ManagedBackfillDecision, ManagedBackfillItem, ManagedHoldResolution, ManagedImportReceipt, MediaItem,
                                     PixelPerson)
from tests.import_world import NOW
from tests.standing_rules import asking
from tests.test_backfill import BackfillWorld, single_photo
from tests.test_backfill_actions import PHOTO, REFUSED_NAME, aside, check_again, row_of
from tests.test_backfill_live_choices import statements

UNKNOWN = "IMG_5003.JPG"
WRITES = ("DELETE", "PUT", "PATCH")


def decisions(world, item_id):
    world.opened.expire_all()
    row = row_of(world, item_id)
    return [(decision.action, decision.decided_by_person_id, decision.prior_reason, decision.upload_name, decision.account_id, decision.undone_at)
            for decision in world.opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row.id)
                                                 .order_by(ManagedBackfillDecision.id))]


def events_of(world, item_id):
    world.opened.expire_all()
    row = row_of(world, item_id)
    return [(event.type, event.detail) for event in world.opened.scalars(select(Event).where(Event.subject == f"backfill {row.id}").order_by(Event.id))]


def state(world, item_id):
    row = row_of(world, item_id)
    return row.outcome, row.reason


def deletions(world):
    return [request for request in world.fake.requests() if request[0] in WRITES]


def all_decisions(world):
    world.opened.expire_all()
    return world.opened.scalars(select(ManagedBackfillDecision)).all()


def expire(world, export):
    world.opened.execute(update(Export).where(Export.id == export.id).values(status="expired"))
    world.opened.commit()


def renamed(world, name, to):
    item = world.google_only_item(name)
    path = world.root / item.path
    moved = path.with_name(to)
    path.rename(moved)
    world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(path=str(moved.relative_to(world.root))))
    world.opened.commit()
    return item.id, moved


def refused_name(test, to=REFUSED_NAME):
    world, export = BackfillWorld.ran(test, single_photo, 1)
    item_id, moved = renamed(world, PHOTO, to)
    return world, export, item_id, moved


def backlog_statements(world, method, at=NOW + 300):
    real = getattr(backfill.Backfill, method)
    counts = []

    def counted(self, only, limit):
        counts.append(statements(world, lambda: real(self, only, limit))[1])
    with mock.patch.object(backfill.Backfill, method, counted):
        world.backfill(at=at)
    return counts


def one_at_a_time(world, at):
    real = backfill.Backfill.standing_backlog
    with mock.patch.object(backfill.Backfill, "standing_backlog", lambda self, only, limit: real(self, only, 1)):
        world.backfill(at=at)


def two_photos(builder):
    builder.photo("IMG_5000.JPG", gps=(45.4, 12.3), part=0)
    builder.photo(PHOTO, gps=(46.1, 11.2), part=0)


SAFE = [("safe_name", None, "name_refused", PHOTO, None, None)]


class RefusedNameTests(unittest.TestCase):
    def test_a_photo_whose_name_immich_refuses_is_sent_under_a_safe_name_as_if_its_owner_had_chosen_it(self):
        world, _export, item_id, moved = refused_name(self)
        before = world.library()
        world.backfill()
        self.assertEqual((world.report(), state(world, item_id), len(world.uploads())), ({}, ("mapped", None), 1))
        self.assertEqual([asset.name for asset in world.fake.state.assets], [PHOTO])
        self.assertEqual(decisions(world, item_id), SAFE)
        self.assertEqual(events_of(world, item_id), [backfill.SAFE_NAME_EVENT])
        self.assertEqual(backfill_decisions.NAME_EVENT, backfill.SAFE_NAME_EVENT[0])
        self.assertEqual((moved.exists(), world.library(), deletions(world)), (True, before, []))

    def test_a_second_batch_sends_nothing_more_and_decides_nothing_more(self):
        world, _export, item_id, _moved = refused_name(self)
        world.backfill()
        world.backfill(at=NOW + 200)
        self.assertEqual((len(world.uploads()), decisions(world, item_id)), (1, SAFE))

    def test_photos_an_earlier_version_left_needing_a_safe_name_are_sent_on_the_next_batch(self):
        world, _export, item_id, _moved = refused_name(self)
        with asking():
            world.backfill()
        self.assertEqual((world.report(), decisions(world, item_id), world.uploads()), ({"name_refused": [REFUSED_NAME]}, [], []))
        world.backfill(at=NOW + 200)
        self.assertEqual((world.report(), state(world, item_id), len(world.uploads())), ({}, ("mapped", None), 1))
        self.assertEqual(decisions(world, item_id), SAFE)
        self.assertEqual(listed(world, item_id), (None, None))

    def test_a_name_with_no_suffix_immich_takes_still_needs_you(self):
        world, _export, item_id, _moved = refused_name(self, "IMG\\5001")
        for at in (NOW + 100, NOW + 200):
            world.backfill(at=at)
            self.assertEqual((world.report(), decisions(world, item_id), world.uploads()), ({"name_refused": ["IMG\\5001"]}, [], []))

    def test_a_photo_whose_export_expired_still_needs_you_and_is_not_sent_under_a_safe_name(self):
        world, export, item_id, _moved = refused_name(self)
        expire(world, export)
        world.backfill()
        self.assertEqual((world.report(), decisions(world, item_id), world.uploads()), ({"export_unfinished": [REFUSED_NAME]}, [], []))

    def test_a_refusal_that_is_not_about_the_name_still_needs_you(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item(PHOTO)
        aside(world, item)
        world.backfill()
        self.assertEqual((world.report(), decisions(world, item.id), world.uploads()), ({"missing": [PHOTO]}, [], []))

    def test_a_live_photo_half_is_never_sent_under_a_safe_name_without_its_owner(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item(PHOTO)
        with mock.patch.object(backfill, "live_half", return_value=True), mock.patch.object(backfill, "live_of", side_effect=lambda opened, wanted: {item.id for _p, item in wanted}):
            renamed(world, PHOTO, REFUSED_NAME)
            world.backfill()
        self.assertEqual((world.report(), decisions(world, item.id), world.uploads()), ({"name_refused": [REFUSED_NAME]}, [], []))

    def test_a_batch_sends_no_more_photos_under_a_safe_name_than_its_limit(self):
        world = BackfillWorld(self)
        world.run_managed(two_photos, parts=1)
        first, _moved = renamed(world, "IMG_5000.JPG", "IMG\\5000.JPG")
        second, _moved = renamed(world, PHOTO, REFUSED_NAME)
        with asking():
            world.backfill()
        one_at_a_time(world, NOW + 200)
        self.assertEqual(([action for action, *_ in decisions(world, first)], decisions(world, second)), (["safe_name"], []))
        one_at_a_time(world, NOW + 300)
        self.assertEqual(decisions(world, second), SAFE)

    def test_photos_that_cannot_take_a_safe_name_never_keep_a_later_one_waiting(self):
        world = BackfillWorld(self)
        world.run_managed(two_photos, parts=1)
        stuck, _moved = renamed(world, "IMG_5000.JPG", "IMG\\5000")
        item_id, _moved = renamed(world, PHOTO, REFUSED_NAME)
        with asking():
            world.backfill()
        self.assertLess(stuck, item_id)
        for at in (NOW + 200, NOW + 300):
            one_at_a_time(world, at)
        self.assertEqual((decisions(world, item_id), decisions(world, stuck), state(world, stuck)), (SAFE, [], ("exception", "name_refused")))

    def test_the_backlog_is_read_in_the_same_number_of_queries_however_long_it_is(self):
        few, many = waiting_names(self, 1), waiting_names(self, 4)
        self.assertEqual(backlog_statements(few, "safe_name_backlog"), backlog_statements(many, "safe_name_backlog"))
        self.assertEqual((many.uploads(), all_decisions(many)), ([], []))


def listed(world, item_id):
    world.opened.expire_all()
    row_id = row_of(world, item_id).id
    found = exceptions.backfill_items().subquery("found")
    state_now = world.opened.scalar(select(found.c.state).where(found.c.id == row_id))
    return state_now, exceptions.backfill_rows(world.opened, [row_id], NOW + 500)[row_id]["actions"] if state_now is not None else None


def waiting_names(test, count):
    world = BackfillWorld(test)

    def build(builder):
        for number in range(count):
            builder.live_photo(f"IMG_30{number:02d}", part=0, video_sidecar=False)
    world.run_managed(build, parts=1)
    for item in world.opened.scalars(select(MediaItem).where(MediaItem.path.startswith("jo/google-only/"))).all():
        world.opened.add(ManagedBackfillItem(person_id=item.person_id, item_id=item.id, outcome="exception", reason="name_refused", checked_at=NOW, since=NOW))
    world.opened.commit()
    return world


def unknown_account(test, rules=True):
    world = BackfillWorld.seeded_world(test)
    item = world.google_only_item(UNKNOWN)
    if rules:
        world.backfill()
    else:
        with asking():
            world.backfill()
        test.assertEqual(state(world, item.id), ("mapped", "no_source_account"))
    return world, item


def second_account(world):
    world.opened.add(GoogleAccount(email="second@x.test", default_person_id=world.ids["jo"], created=1.0))
    world.opened.commit()


def no_account(world):
    world.opened.execute(update(GoogleAccount).where(GoogleAccount.id == world.account).values(default_person_id=world.ids["sam"]))
    world.opened.execute(delete(PixelPerson).where(PixelPerson.person_id == world.ids["jo"]))
    world.opened.commit()


class OneAccountTests(unittest.TestCase):
    def chosen(self, world):
        return [("source_account", None, "no_source_account", None, world.account, None)]

    def test_a_photo_of_a_person_with_one_google_account_takes_it_as_its_source_as_if_its_owner_had_chosen_it(self):
        world = BackfillWorld.seeded_world(self)
        before = world.library()
        world.backfill()
        item = world.google_only_item(UNKNOWN)
        self.assertEqual(state(world, item.id), ("mapped", None))
        self.assertNotIn("no_source_account", world.report())
        self.assertEqual(decisions(world, item.id), self.chosen(world))
        self.assertEqual(events_of(world, item.id), [backfill.ACCOUNT_EVENT])
        self.assertEqual(backfill_decisions.MORE_EVENTS[backfill_decisions.SOURCE_ACCOUNT], backfill.ACCOUNT_EVENT)
        self.assertTrue(pixel_source.returns_home(world.opened, row_of(world, item.id).version_id, world.account))
        self.assertEqual((world.library(), deletions(world)), (before, []))

    def test_photos_an_earlier_version_left_without_a_source_account_take_the_one_account_on_the_next_batch(self):
        world, item = unknown_account(self, rules=False)
        uploads = len(world.uploads())
        world.backfill(at=NOW + 200)
        self.assertEqual((state(world, item.id), decisions(world, item.id), len(world.uploads())), (("mapped", None), self.chosen(world), uploads))
        world.backfill(at=NOW + 300)
        self.assertEqual(decisions(world, item.id), self.chosen(world))

    def test_a_person_with_several_or_no_google_accounts_still_needs_you(self):
        for change in (second_account, no_account):
            with self.subTest(change=change.__name__):
                world = BackfillWorld.seeded_world(self)
                change(world)
                item = world.google_only_item(UNKNOWN)
                for at in (NOW + 100, NOW + 200):
                    world.backfill(at=at)
                    self.assertEqual((state(world, item.id), decisions(world, item.id)), (("mapped", "no_source_account"), []))

    def test_a_second_account_found_under_the_write_lock_stops_the_choice(self):
        world, item = unknown_account(self, rules=False)
        real, calls = accounts.accounts_serving, []

        def serving(opened, person_id):
            calls.append(person_id)
            return real(opened, person_id) | (set() if len(calls) == 1 else {999_999})
        with mock.patch.object(accounts, "accounts_serving", side_effect=serving):
            world.backfill(at=NOW + 200)
        self.assertGreater(len(calls), 1)
        self.assertEqual((state(world, item.id), decisions(world, item.id)), (("mapped", "no_source_account"), []))

    def test_a_photo_left_off_the_pixels_or_chosen_by_its_owner_is_not_chosen_again(self):
        world, item = unknown_account(self, rules=False)
        row_id = row_of(world, item.id).id
        backfill_decisions.off_pixels(world.opened, row_id, world.ids["jo"], NOW + 150)
        world.opened.commit()
        world.backfill(at=NOW + 200)
        self.assertEqual([action for action, *_ in decisions(world, item.id)], ["off_pixels"])

    def test_a_batch_takes_the_one_account_for_no_more_photos_than_its_limit(self):
        world, item = unknown_account(self, rules=False)
        other = world.google_only_item(PHOTO).id
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == other).values(outcome="mapped", reason="no_source_account"))
        world.opened.commit()
        one_at_a_time(world, NOW + 200)
        self.assertEqual((decisions(world, other), decisions(world, item.id)), (self.chosen(world), []))
        one_at_a_time(world, NOW + 300)
        self.assertEqual(decisions(world, item.id), self.chosen(world))

    def test_photos_whose_copies_are_being_removed_never_keep_a_later_one_waiting(self):
        world, item = unknown_account(self, rules=False)
        stuck = world.google_only_item(PHOTO).id
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == stuck).values(outcome="mapped", reason="no_source_account"))
        world.opened.commit()
        self.assertLess(stuck, item.id)
        removing = backfill.copy_removals.removing
        with mock.patch.object(backfill.copy_removals, "removing", side_effect=lambda opened, ids: removing(opened, ids) | ({stuck} & set(ids))):
            for at in (NOW + 200, NOW + 300):
                one_at_a_time(world, at)
        self.assertEqual((decisions(world, item.id), decisions(world, stuck)), (self.chosen(world), []))

    def test_the_backlog_is_read_in_the_same_number_of_queries_however_long_it_is(self):
        counts = []
        for count in (1, 4):
            world, _item = unknown_account(self, rules=False)
            second_account(world)
            names = [f"IMG_500{number}.JPG" for number in range(1, 1 + count)]
            world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id.in_([world.google_only_item(name).id for name in names]))
                                 .values(outcome="mapped", reason="no_source_account"))
            world.opened.commit()
            counts.append(backlog_statements(world, "account_backlog"))
            self.assertEqual(all_decisions(world), [])
        self.assertEqual(counts[0], counts[1])


HELD_TEXT = "private\x01description"


def unwritable_photo(test, rules=True):
    world, export = BackfillWorld.ran(test, single_photo, 1)
    item = world.google_only_item(PHOTO)
    item.sidecar_json = json.dumps(json.loads(item.sidecar_json) | {"description": HELD_TEXT})
    world.opened.commit()
    if rules:
        world.backfill()
    else:
        with asking():
            world.backfill()
    return world, export, item


def receipt_of(world):
    world.opened.expire_all()
    return world.opened.scalars(select(ManagedImportReceipt)).one()


def resolutions(world):
    world.opened.expire_all()
    return [(row.hold, row.action, row.state, row.decided_by_person_id) for row in world.opened.scalars(select(ManagedHoldResolution).order_by(ManagedHoldResolution.id))]


def tick(world, now=NOW + 250):
    finish_export.finish_ready(world.opened, world.settings, now, world.tools)
    world.opened.expire_all()


def undated(builder):
    builder.photo(PHOTO, form=None, part=0)


RECORDED = [("unwritable", "drop_description", "recorded", None)]


class UnwritableDescriptionTests(unittest.TestCase):
    def test_a_photo_whose_description_cannot_be_written_is_sent_without_it_as_if_its_owner_had_chosen_so(self):
        world, _export, item = unwritable_photo(self)
        before = world.library()
        receipt = receipt_of(world)
        self.assertEqual((receipt.metadata_hold, resolutions(world), world.uploads()), ("unwritable", RECORDED, []))
        detail = exceptions.hold_detail(world.opened, receipt.id, NOW + 120)
        self.assertEqual((detail["state"], detail["hold"]["decisions"][0]["made_by"]), ("on_it", "unknown"))
        found = world.opened.execute(select(Event.type, Event.detail).where(Event.subject == f"receipt {receipt.id}", Event.type == hold_resolutions.RESOLVED_EVENT)).all()
        self.assertEqual(found, [(hold_resolutions.RESOLVED_EVENT, "unwritable drop_description")])
        tick(world)
        receipt = receipt_of(world)
        self.assertEqual((receipt.state, resolutions(world)[0][2], len(world.uploads())), ("committed", "applied", 1))
        self.assertNotIn(b"private", world.fake.state.assets[0].sidecar)
        world.backfill(at=NOW + 400)
        self.assertEqual((state(world, item.id), world.report()), (("mapped", None), {}))
        self.assertEqual((world.library(), deletions(world)), (before, []))

    def test_a_second_batch_decides_nothing_more(self):
        world, _export, _item = unwritable_photo(self)
        world.backfill(at=NOW + 200)
        self.assertEqual(resolutions(world), RECORDED)

    def test_photos_an_earlier_version_left_holding_an_unwritable_description_go_without_it_on_the_next_batch(self):
        world, _export, item = unwritable_photo(self, rules=False)
        self.assertEqual((world.report(), resolutions(world)), ({"unwritable": [PHOTO]}, []))
        world.backfill(at=NOW + 200)
        self.assertEqual(resolutions(world), RECORDED)
        tick(world, NOW + 300)
        world.backfill(at=NOW + 400)
        self.assertEqual((state(world, item.id), len(world.uploads())), (("mapped", None), 1))

    def test_an_undone_choice_is_not_made_again_even_when_its_owner_checks_again(self):
        world, _export, item = unwritable_photo(self)
        receipt_id = receipt_of(world).id
        hold_resolutions.undo(world.opened, receipt_id, world.ids["jo"], NOW + 150)
        world.opened.commit()
        for at in (NOW + 200, NOW + 300):
            world.backfill(at=at)
            self.assertEqual([row[2] for row in resolutions(world)], ["undone"])
        check_again(world, row_of(world, item.id).id, at=NOW + 400)
        self.assertEqual([row[2] for row in resolutions(world)], ["undone"])
        self.assertEqual((world.report(), world.uploads()), ({"unwritable": [PHOTO]}, []))

    def test_another_hold_still_needs_you(self):
        world = BackfillWorld.ran(self, undated, 1)[0]
        world.backfill()
        self.assertEqual((world.report(), resolutions(world), world.uploads()), ({"no_instant": [PHOTO]}, [], []))

    def test_a_photo_whose_export_expired_still_needs_you(self):
        world, export = BackfillWorld.ran(self, single_photo, 1)
        item = world.google_only_item(PHOTO)
        item.sidecar_json = json.dumps(json.loads(item.sidecar_json) | {"description": HELD_TEXT})
        expire(world, export)
        world.backfill()
        self.assertEqual((world.report(), resolutions(world), world.uploads()), ({"export_unfinished": [PHOTO]}, [], []))

    def test_a_batch_drops_no_more_descriptions_than_its_limit(self):
        world = BackfillWorld(self)
        world.run_managed(two_photos, parts=1)
        for item in world.opened.scalars(select(MediaItem).where(MediaItem.path.startswith("jo/google-only/"))).all():
            item.sidecar_json = json.dumps(json.loads(item.sidecar_json) | {"description": HELD_TEXT})
        world.opened.commit()
        with asking():
            world.backfill()
        first, second = [held.id for held in world.opened.scalars(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id)).all()]
        one_at_a_time(world, NOW + 200)
        world.opened.expire_all()
        self.assertEqual(world.opened.scalars(select(ManagedHoldResolution.receipt_id)).all(), [first])
        one_at_a_time(world, NOW + 300)
        world.opened.expire_all()
        self.assertEqual(sorted(world.opened.scalars(select(ManagedHoldResolution.receipt_id)).all()), [first, second])

    def test_holds_that_cannot_go_without_their_description_never_keep_a_later_one_waiting(self):
        world = BackfillWorld(self)
        world.run_managed(two_photos, parts=1)
        for item in world.opened.scalars(select(MediaItem).where(MediaItem.path.startswith("jo/google-only/"))).all():
            item.sidecar_json = json.dumps(json.loads(item.sidecar_json) | {"description": HELD_TEXT})
        world.opened.commit()
        with asking():
            world.backfill()
        first, second = world.opened.scalars(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id)).all()
        first.expected_bytes += 1
        world.opened.commit()
        for at in (NOW + 200, NOW + 300):
            one_at_a_time(world, at)
        world.opened.expire_all()
        found = world.opened.execute(select(ManagedHoldResolution.receipt_id, ManagedHoldResolution.action)).all()
        self.assertEqual(found, [(second.id, "drop_description")])

    def test_the_backlog_is_read_in_the_same_number_of_queries_however_long_it_is(self):
        counts = []
        for count in (1, 4):
            world = BackfillWorld(self)

            def build(builder, count=count):
                for number in range(count):
                    builder.photo(f"IMG_51{number:02d}.JPG", gps=(45.4, 12.3), part=0)
            world.run_managed(build, parts=1)
            for item in world.opened.scalars(select(MediaItem).where(MediaItem.path.startswith("jo/google-only/"))).all():
                item.sidecar_json = json.dumps(json.loads(item.sidecar_json) | {"description": HELD_TEXT})
            world.opened.commit()
            with asking():
                world.backfill()
            for receipt in world.opened.scalars(select(ManagedImportReceipt)).all():
                hold_resolutions.resolve(world.opened, receipt.id, "drop_description", None, None, world.ids["jo"], NOW + 150)
                hold_resolutions.undo(world.opened, receipt.id, world.ids["jo"], NOW + 160)
            world.opened.commit()
            counts.append(backlog_statements(world, "description_backlog"))
            self.assertEqual([row[2] for row in resolutions(world)], ["undone"] * count)
        self.assertEqual(counts[0], counts[1])


if __name__ == "__main__":
    unittest.main()
