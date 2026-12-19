import itertools
import unittest
from unittest import mock

from sqlalchemy import MetaData, delete, select, update

from darkroom.domain import backfill, backfill_live
from darkroom.storage import kept_log
from darkroom.storage.models import (DedupeDecision, DuplicateRemoval, Export, ImmichAsset, ManagedBackfillDecision, ManagedBackfillItem, ManagedImportIntent,
                                     ManagedImportReceipt, MediaItem, TakeoutEntry)
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import NO_PAUSE, BackfillWorld, live_only
from tests.test_backfill_actions import row_of
from tests.test_backfill_dead_ends import SINGLE, STILL, VIDEO, phone_partnered_halves, timed_halves, unlinked_phone_video
from tests.test_backfill_live_choices import ambiguous_world

LIVE_STILL, LIVE_VIDEO = "IMG_3001.HEIC", "IMG_3001.MOV"
REASONS = ("live_partial", "live_ambiguous")
PARTS = (REASONS, ("phone", "takeout", "other"), ("still", "video", "other"))


def opted(world):
    jo = world.jo()
    jo.managed_backfill = backfill.ON
    world.opened.commit()
    return jo


def held(test, world):
    jo = opted(world)
    found = backfill.Backfill(world.opened, world.settings, world.photos, jo, mock.Mock(spec=[]), NOW + 100, NO_PAUSE).held_halves()
    counts = {key: value for key, value in found.items() if key != "items"}
    test.assertEqual(sum(counts.values()), found["items"])
    for key in counts:
        reason, source, half, cause = key.split(backfill.SEPARATOR)
        test.assertTrue(all(part in allowed for part, allowed in zip((reason, source, half), PARTS, strict=True)), key)
        test.assertIn(cause, backfill.HELD_CAUSES)
    return found


def hold(world, items, reason="live_partial"):
    for item in items:
        world.opened.add(ManagedBackfillItem(person_id=item.person_id, item_id=item.id, outcome="exception", reason=reason, checked_at=NOW, since=NOW))
    world.opened.commit()


def takeouts(world, *names):
    return [world.google_only_item(name) for name in names]


def timed(test, reason="live_partial"):
    world = BackfillWorld.ran(test, timed_halves, 1)[0]
    hold(world, takeouts(world, STILL, VIDEO), reason)
    return world


def paired(test):
    world = BackfillWorld.ran(test, live_only, 1)[0]
    hold(world, takeouts(world, LIVE_STILL, LIVE_VIDEO))
    return world


def phone_halves(test):
    world = BackfillWorld(test)
    still, video = world.phone_live()
    items = [world.item(f"jo/originals/immich/2024/{asset.name}") for asset in (still, video)]
    hold(world, items)
    return world, still, video, items


def counted(reason, source, cause, still=0, video=0):
    return {f"{reason}__{source}__{half}__{cause}": number for half, number in (("still", still), ("video", video)) if number}


def everything(world):
    world.opened.expire_all()
    meta = MetaData()
    with world.engine.connect() as connection:
        meta.reflect(connection)
        return {table.name: sorted(map(repr, connection.execute(select(table)).all())) for table in meta.sorted_tables}


class TakeoutCauseTests(unittest.TestCase):
    def test_halves_nothing_refuses_are_counted_as_such_and_the_next_batch_sends_them(self):
        world = timed(self)
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "takeout", "nothing_refuses", 1, 1)})
        world.backfill()
        self.assertEqual(held(self, world), {"items": 0})

    def test_halves_held_as_ambiguous_that_nothing_refuses_now_are_waiting_for_check_again(self):
        world = timed(self, "live_ambiguous")
        self.assertEqual(held(self, world), {"items": 2, **counted("live_ambiguous", "takeout", "ambiguity_gone_not_retried", 1, 1)})

    def test_a_photo_that_is_no_longer_a_half_is_counted_by_that(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        hold(world, takeouts(world, SINGLE))
        self.assertEqual(held(self, world), {"items": 1, **counted("live_partial", "takeout", "no_longer_a_half", still=1)})

    def test_the_batchs_own_filters_come_first(self):
        cases = {
            "unknown_contents": lambda world, item: setattr(item, "sha1", backfill.UNKNOWN_SHA1),
            "outside_folders": lambda world, item: setattr(item, "path", item.path.replace("/google-only/", "/elsewhere/")),
            "other_person": lambda world, item: setattr(item, "person_id", world.ids["sam"]),
            "motion_recorded": lambda world, item: setattr(row_of(world, item.id), "motion", "differs"),
            "export_expired": lambda world, item: setattr(world.opened.get(Export, item.export_id), "status", "expired"),
            "export_importing": lambda world, item: setattr(world.opened.get(Export, item.export_id), "status", "importing"),
        }
        for cause, change in cases.items():
            with self.subTest(cause=cause):
                world = timed(self)
                still = world.google_only_item(STILL)
                change(world, still)
                world.opened.commit()
                found = held(self, world)
                self.assertEqual(found[f"live_partial__takeout__still__{cause}"], 1)

    def test_a_transferred_photo_is_counted_as_transferred(self):
        world = timed(self)
        with mock.patch.object(backfill.transfer_ledger, "transferred", return_value=True):
            self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "takeout", "transferred", 1, 1)})

    def test_each_refusal_of_the_lone_half_step_is_counted_by_name(self):
        def receipt(world, item):
            intent = ManagedImportIntent(person_id=item.person_id, export_id=item.export_id, owner_id=str(world.jo().immich_user_id), kind=backfill.KIND,
                                         resource_manifest=backfill.MANIFEST, created_at=NOW)
            world.opened.add(intent)
            world.opened.flush()
            key = f"{backfill.KEY}{item.id}"
            world.opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=key, compound_key=key, source_sha1=item.sha1, expected_bytes=item.bytes,
                                                  expected_metadata="{}", updated_at=NOW))

        def removal(world, item):
            world.opened.add(DuplicateRemoval(person_id=item.person_id, kept_item_id=item.id, removed_item_id=None, kept_path=item.path, kept_sha1=item.sha1,
                                              removed_path="jo/originals/immich/gone.jpg", removed_sha1="b" * 40, removed_source="phone",
                                              rule="takeout_better", tier=2, state="pending", created_at=NOW))

        def choice(world, item):
            world.opened.add(ManagedBackfillDecision(backfill_item_id=row_of(world, item.id).id, action="split", prior_reason="live_partial", prior_since=NOW,
                                                     decided_at=NOW))

        def matched(world, item):
            video = world.google_only_item(VIDEO)
            world.opened.execute(update(DedupeDecision).where(DedupeDecision.takeout_item_id == video.id).values(tier=1))

        for cause, change in {"may_be_in_immich": receipt, "copy_being_removed": removal, "live_choice_recorded": choice,
                              "represented_by_match": matched}.items():
            with self.subTest(cause=cause):
                world = timed(self)
                change(world, world.google_only_item(STILL))
                world.opened.commit()
                self.assertEqual(held(self, world)[f"live_partial__takeout__still__{cause}"], 1)

    def test_a_half_whose_companion_is_a_phone_original_is_counted_by_how_it_is_one(self):
        world = phone_partnered_halves(self, 2)
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "takeout", "represented_by_phone_match", video=2)})
        phone = world.item("jo/originals/IMG_4000.HEIC")
        world.opened.execute(update(TakeoutEntry).where(TakeoutEntry.name.endswith("IMG_4000.HEIC")).values(item_id=phone.id))
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "takeout", "represented_by_phone", video=1),
                                             **counted("live_partial", "takeout", "represented_by_phone_match", video=1)})

    def test_a_pair_the_takeout_paths_still_name_is_counted_by_why_its_halves_wait(self):
        world = paired(self)
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "takeout", "paired_not_retried", 1, 1)})
        video = world.google_only_item(LIVE_VIDEO)
        world.opened.add(ManagedBackfillDecision(backfill_item_id=row_of(world, video.id).id, action="split", prior_reason="live_partial", prior_since=NOW,
                                                 decided_at=NOW))
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "takeout", "partner_chose_alone", still=1),
                                             **counted("live_partial", "takeout", "live_choice_recorded", video=1)})
        world.opened.execute(delete(ManagedBackfillDecision))
        row = row_of(world, video.id)
        row.outcome, row.reason = backfill.OWNER_DECLINED, None
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 1, **counted("live_partial", "takeout", "partner_left_out", still=1)})

    def test_halves_of_a_live_photo_frozen_for_sending_are_counted_as_frozen(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets") else None
        world.backfill()
        world.opened.execute(update(ManagedBackfillItem).values(reason="live_partial"))
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "takeout", "frozen_compound", 1, 1)})

    def test_ambiguous_halves_are_counted_by_why_their_paths_are_ambiguous(self):
        world = ambiguous_world(self)
        self.assertEqual(held(self, world), {"items": 3, **counted("live_ambiguous", "takeout", "ambiguous_several_videos", 1, 2)})

    def test_two_stills_for_one_video_and_the_pairs_they_propose_are_counted_apart(self):
        world = BackfillWorld(self)

        def two_stills(builder):
            live_only(builder)
            builder.photo("IMG_3001.JPG", part=0)

        world.run_managed(two_stills, parts=1)
        world.backfill()
        self.assertEqual(world.report(), {"live_ambiguous": ["IMG_3001.HEIC", "IMG_3001.JPG", "IMG_3001.MOV"]})
        self.assertEqual(held(self, world), {"items": 3, **counted("live_ambiguous", "takeout", "ambiguous_several_stills", still=2),
                                             **counted("live_ambiguous", "takeout", "ambiguous_conflicting_pairs", video=1)})


class PhoneCauseTests(unittest.TestCase):
    def test_a_phone_pair_that_stands_now_waits_for_check_again(self):
        world = phone_halves(self)[0]
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "phone", "phone_pair_not_retried", 1, 1)})

    def test_a_phone_pair_whose_immich_rows_changed_is_counted_as_changed(self):
        world, _still, video, _items = phone_halves(self)
        world.opened.execute(update(ImmichAsset).where(ImmichAsset.asset_id == video.id).values(status="waiting"))
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "phone", "phone_pair_changed", 1, 1)})

    def test_a_phone_half_whose_partner_is_not_recorded_or_not_an_original_is_counted_by_which(self):
        world, _still, video, (still_item, video_item) = phone_halves(self)
        world.opened.execute(delete(ImmichAsset).where(ImmichAsset.asset_id == video.id))
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "phone", "phone_partner_unrecorded", still=1),
                                             **counted("live_partial", "phone", "no_longer_a_half", video=1)})
        world, _still, _video, (still_item, video_item) = phone_halves(self)
        world.opened.execute(update(MediaItem).where(MediaItem.id == still_item.id).values(path="jo/originals/legacy/IMG_7002.JPG"))
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "phone", "outside_folders", still=1),
                                             **counted("live_partial", "phone", "phone_partner_not_original", video=1)})

    def test_a_phone_half_whose_partner_was_left_out_is_counted_as_such(self):
        world, _still, _video, (still_item, video_item) = phone_halves(self)
        row = row_of(world, video_item.id)
        row.outcome, row.reason = backfill.OWNER_DECLINED, None
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 1, **counted("live_partial", "phone", "partner_left_out", still=1)})

    def test_a_phone_original_recorded_in_immich_as_a_live_photo_but_not_as_one_linked_pair_is_counted_as_unlinked(self):
        world = unlinked_phone_video(self)[0]
        world.backfill()
        self.assertEqual(held(self, world), {"items": 1, **counted("live_partial", "phone", "phone_live_unlinked", video=1)})


class ReadOnlyTests(unittest.TestCase):
    def test_counting_changes_no_row_receipt_decision_file_or_immich_asset(self):
        for build in (paired, timed, lambda test: phone_halves(test)[0], ambiguous_world):
            with self.subTest(build=build):
                world = build(self)
                opted(world)
                before, files, requests = everything(world), world.library(), list(world.fake.requests())
                held(self, world)
                self.assertEqual((everything(world), world.library(), world.fake.requests()), (before, files, requests))

    def test_the_lone_half_step_and_the_count_agree_on_which_halves_nothing_refuses(self):
        world = timed(self)
        world.opened.add(ManagedBackfillDecision(backfill_item_id=row_of(world, world.google_only_item(VIDEO).id).id, action="split", prior_reason="live_partial",
                                                 prior_since=NOW, decided_at=NOW))
        world.opened.commit()
        self.assertEqual(held(self, world), {"items": 2, **counted("live_partial", "takeout", "nothing_refuses", still=1),
                                             **counted("live_partial", "takeout", "live_choice_recorded", video=1)})
        world.backfill()
        self.assertEqual(world.report(), {"live_partial": [VIDEO]})


class LoggedTests(unittest.TestCase):
    def logged(self, world, **kwargs):
        with mock.patch.object(backfill.monitoring, "log", wraps=backfill.monitoring.log) as logged:
            summary = world.backfill(**kwargs)
        return summary, [call.kwargs for call in logged.call_args_list if call.args == (backfill.HELD_EVENT,)]

    def test_every_batch_logs_the_count_even_with_nothing_else_to_do_and_names_no_photo(self):
        world = paired(self)
        with no_leaks(self, "IMG_3001", "google-only", world.jo().slug + "/google"):
            summary, lines = self.logged(world)
        self.assertEqual(summary.handled, 0)
        self.assertEqual(lines, [{"person": world.ids["jo"], "items": 2, **counted("live_partial", "takeout", "paired_not_retried", 1, 1)}])

    def test_a_batch_with_no_held_halves_logs_none_held_and_reads_no_companions(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        world.backfill()
        with mock.patch.object(backfill, "live_halves", wraps=backfill.live_halves) as scanned:
            _summary, lines = self.logged(world, at=NOW + 200)
        self.assertEqual((lines, scanned.call_count), ([{"person": world.ids["jo"], "items": 0}], 0))

    def test_check_again_on_one_photo_does_not_count(self):
        world = paired(self)
        with mock.patch.object(backfill.monitoring, "log", wraps=backfill.monitoring.log) as logged:
            backfill.run_item(world.opened, world.settings, world.photos, row_of(world, world.google_only_item(LIVE_STILL).id).id, NOW + 300, tools=NO_PAUSE)
        self.assertNotIn((backfill.HELD_EVENT,), [call.args for call in logged.call_args_list])


class CodesTests(unittest.TestCase):
    def test_every_count_name_is_one_the_kept_log_keeps(self):
        for reason, source, half, cause in itertools.product(*PARTS, backfill.HELD_CAUSES):
            self.assertIsNotNone(kept_log.FIELD_NAME.fullmatch(backfill.SEPARATOR.join((reason, source, half, cause))))

    def test_every_ambiguity_the_takeout_paths_can_give_has_a_meaning(self):
        for cause in (backfill_live.SEVERAL_STILLS, backfill_live.SEVERAL_VIDEOS, backfill_live.CONFLICTING_PAIRS):
            self.assertIn(f"ambiguous_{cause}", backfill.HELD_CAUSES)


if __name__ == "__main__":
    unittest.main()
