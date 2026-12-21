import json
import math
import unittest
from unittest import mock

from sqlalchemy import select, update

from darkroom import monitoring
from darkroom.domain import hold_automatic, hold_resolutions, managed_ingest, managed_metadata, managed_upload
from darkroom.domain.ingest import finish_export, heartbeat, hold_apply, hold_readback, offset_release, same_shot_apply, tick_steps, vanished_copies
from darkroom.storage.models import ManagedHoldResolution, ManagedImportReceipt
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_managed_ingest import KEY, SECRET, ManagedWorld
from tests.test_offset_release import NAME, OLD_RULE, clock_photo


def three_photos(builder):
    for name in ("IMG_4101.JPG", "IMG_4102.JPG", "IMG_4103.JPG"):
        clock_photo(builder, name)


class Clock:
    def __init__(self, step=0.0):
        self.now, self.step = 0.0, step

    def __call__(self):
        self.now += self.step
        return self.now


def logged_lines(calls, event):
    return [call.kwargs for call in calls.call_args_list if call.args == (event,)]


class TickWorld:
    def __init__(self, test, build=clock_photo):
        self.world = ManagedWorld(test)
        with OLD_RULE:
            self.export = self.world.run_managed(build, parts=1)
        self.receipts = self.world.opened.scalars(select(ManagedImportReceipt.id).order_by(ManagedImportReceipt.id)).all()

    def tick(self, now, **given):
        finish_export.finish_ready(self.world.opened, self.world.settings, now, self.world.tools, **given)
        self.world.opened.expire_all()

    def receipt(self, receipt_id):
        self.world.opened.expire_all()
        return self.world.opened.get(ManagedImportReceipt, receipt_id)


class PictureTests(unittest.TestCase):
    def test_the_canonical_picture_of_an_export_is_built_once_per_tick_for_every_held_receipt_of_it(self):
        world = TickWorld(self, three_photos)
        self.assertEqual(len(world.receipts), 3)
        with mock.patch.object(finish_export, "canonical", wraps=finish_export.canonical) as built:
            world.tick(NOW + 100)
        self.assertEqual(built.call_count, 1)
        self.assertEqual([world.receipt(each).state for each in world.receipts], ["committed"] * 3)

    def test_the_picture_is_built_again_when_the_exports_entries_change(self):
        world = TickWorld(self)
        pictures = finish_export.Pictures()
        opened, export = world.world.opened, world.export
        first = pictures.of(opened, export)
        self.assertIs(pictures.of(opened, export), first)
        entry = next(iter(first.units.values())).root
        opened.execute(update(type(entry)).where(type(entry).id == entry.id).values(decision_id=None))
        second = pictures.of(opened, export)
        opened.rollback()
        self.assertIsNot(second, first)
        self.assertEqual(pictures.built, 2)

    def test_a_source_read_through_the_shared_picture_is_the_one_read_without_it(self):
        world = TickWorld(self, three_photos)
        opened, photos, settings = world.world.opened, world.world.photos, world.world.settings
        pictures = finish_export.Pictures()
        for receipt_id in world.receipts:
            receipt = opened.get(ManagedImportReceipt, receipt_id)
            person = world.world.jo()
            seen = []
            for given in ({}, {"pictures": pictures}):
                with finish_export.contextlib.ExitStack() as stack:
                    found = finish_export.source_for_resolution(opened, settings, photos, stack, receipt, world.export, person, **given)
                    seen.append((found.filename, found.sidecar, found.entry.id, found.handle.read()))
            self.assertEqual(seen[0], seen[1])
        self.assertEqual(pictures.built, 1)


class IsolationTests(unittest.TestCase):
    def test_a_step_that_raises_is_logged_by_name_and_type_and_the_later_steps_still_run(self):
        world = TickWorld(self)
        with (mock.patch.object(hold_apply, "apply", side_effect=ZeroDivisionError("boom")), mock.patch.object(tick_steps, "QUIET_SECONDS", math.inf),
              mock.patch.object(monitoring, "log", wraps=monitoring.log) as logged):
            world.tick(NOW + 100)
        self.assertEqual(logged_lines(logged, "finish step failed"), [{"step": "hold resolutions", "error": "ZeroDivisionError"}])
        self.assertEqual(world.receipt(world.receipts[0]).state, "committed")
        steps = [line["step"] for line in logged_lines(logged, "finish step")]
        self.assertEqual(steps, ["hold resolutions", "offset releases"])

    def test_every_step_runs_after_each_earlier_one_raised(self):
        names = {"finish exports": (finish_export, "finish_exports"), "kept photos": (finish_export.managed_ingest, "send_kept"),
                 "automatic hold resolutions": (hold_automatic, "record"), "offset releases": (offset_release, "apply"),
                 "vanished copies": (vanished_copies, "apply"), "same-shot uploads": (same_shot_apply, "send_released")}
        world = TickWorld(self)
        patches = [mock.patch.object(module, name, side_effect=RuntimeError("boom")) for module, name in names.values()]
        for each in patches:
            each.start()
        try:
            with mock.patch.object(monitoring, "log") as logged:
                world.tick(NOW + 100)
        finally:
            for each in patches:
                each.stop()
        self.assertEqual(sorted(line["step"] for line in logged_lines(logged, "finish step failed")), sorted(names))
        self.assertEqual(sorted(line["step"] for line in logged_lines(logged, "finish step") if line["failed"]), sorted(names))

    def test_the_beat_is_told_each_step_by_name(self):
        world = TickWorld(self)
        seen = []
        world.tick(NOW + 100, beat=seen.append)
        self.assertEqual(seen, ["automatic hold resolutions", "hold resolutions", "offset releases", "vanished copies", "same-shot releases", "same-shot uploads",
                                "finish exports", "unfinished exports", "kept photos", "release alerts"])

    def test_the_hold_steps_are_done_before_finish_exports_starts_and_finish_exports_still_runs_in_the_same_tick(self):
        world = TickWorld(self)
        released = world.receipts[0]
        seen = []
        finishing = finish_export.finish_exports

        def finish_exports(*args, **kwargs):
            seen.append(world.receipt(released).state)
            return finishing(*args, **kwargs)

        with mock.patch.object(finish_export, "finish_exports", side_effect=finish_exports):
            world.tick(NOW + 100)
        self.assertEqual(seen, ["committed"])

    def test_a_tick_stopped_inside_finish_exports_has_already_done_the_hold_steps(self):
        class Stopped(BaseException):
            pass

        world = TickWorld(self)
        with mock.patch.object(finish_export, "finish_exports", side_effect=Stopped), self.assertRaises(Stopped):
            world.tick(NOW + 100)
        self.assertEqual(world.receipt(world.receipts[0]).state, "committed")

    def test_the_tick_logs_counts_and_receipt_numbers_only(self):
        world = TickWorld(self)
        with no_leaks(self, NAME, KEY, SECRET, world.world.fake.url), mock.patch.object(monitoring, "log", wraps=monitoring.log) as logged:
            world.tick(NOW + 100)
        releases = logged_lines(logged, "offset releases")
        self.assertEqual(releases[0]["released"], 1)
        self.assertEqual(releases[0]["sent"], 1)
        for line in logged_lines(logged, "finish step") + releases:
            self.assertTrue(all(isinstance(value, int | bool) or key == "step" for key, value in line.items()), line)
        held = next(line for line in logged_lines(logged, "finish step") if line["step"] == "offset releases")
        self.assertEqual((held["considered"], held["done"], held["slowest"]), (2, 2, world.receipts[0]))


class BudgetTests(unittest.TestCase):
    def test_a_step_whose_time_is_spent_starts_no_more_receipts_and_they_are_reached_on_the_next_tick(self):
        world = TickWorld(self, three_photos)
        step = tick_steps.Step("offset releases", 10.0, Clock(4.0))
        source = finish_export.Pictures()
        counts = offset_release.apply(world.world.opened, world.world.settings, world.world.photos, NOW + 100, world.world.tools,
                                      lambda stack, receipt, export, person: finish_export.source_for_resolution(
                                          world.world.opened, world.world.settings, world.world.photos, stack, receipt, export, person, source), step)
        self.assertTrue(step.stopped)
        self.assertEqual(counts["released"] + counts["sent"], 1)
        self.assertGreater(counts["not_reached"], 0)
        self.assertIn("prepared", [world.receipt(each).state for each in world.receipts])
        world.tick(NOW + 200)
        self.assertEqual([world.receipt(each).state for each in world.receipts], ["committed"] * 3)

    def test_a_step_without_a_budget_is_never_over(self):
        step = tick_steps.Step("any", None, Clock(1000.0))
        self.assertFalse(step.over())

    def test_new_owner_decisions_come_before_ones_tried_already(self):
        rest = tick_steps.Rest()
        rest.unchanged("resolution", 1, (), NOW)
        rest.unchanged("resolution", 3, (), NOW)
        self.assertEqual(rest.failing_last("resolution", [1, 2, 3, 4]), [2, 4, 1, 3])
        self.assertEqual(tick_steps.Rest(remembers=False).failing_last("resolution", [1, 2, 3]), [1, 2, 3])


class RestTests(unittest.TestCase):
    def reads(self, world, at, rest):
        with OLD_RULE, mock.patch.object(hold_apply, "tags_of", wraps=hold_apply.tags_of) as read:
            world.tick(at, rest=rest)
        return read.call_count

    def test_a_still_held_receipt_that_reading_did_not_change_is_not_read_again_until_its_wait_is_over(self):
        world = TickWorld(self)
        rest = tick_steps.Rest()
        self.assertEqual(offset_release.held_due(world.world.opened, NOW + 100), world.receipts)
        self.assertEqual(self.reads(world, NOW + 100, rest), 1)
        self.assertEqual(world.receipt(world.receipts[0]).metadata_hold, "unknown_offset")
        self.assertEqual(self.reads(world, NOW + 160, rest), 0)
        self.assertEqual(self.reads(world, NOW + 100 + 2 * tick_steps.FIRST_WAIT + 1, rest), 1)
        self.assertEqual(self.reads(world, NOW + 100 + 4 * tick_steps.FIRST_WAIT + 1, rest), 0)
        self.assertEqual(self.reads(world, NOW + 100 + 6 * tick_steps.FIRST_WAIT + 2, rest), 1)

    def test_without_a_remembered_rest_every_tick_reads_as_before(self):
        world = TickWorld(self)
        self.assertEqual(self.reads(world, NOW + 100, None), 1)
        self.assertEqual(self.reads(world, NOW + 160, None), 1)

    def test_a_receipt_that_changed_is_read_at_once_whatever_its_wait(self):
        world = TickWorld(self)
        rest = tick_steps.Rest()
        self.assertEqual(self.reads(world, NOW + 100, rest), 1)
        world.world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == world.receipts[0]).values(updated_at=NOW + 150))
        world.world.opened.commit()
        self.assertEqual(self.reads(world, NOW + 160, rest), 1)

    def test_a_resting_release_is_released_once_its_wait_is_over_like_before(self):
        world = TickWorld(self)
        rest = tick_steps.Rest()
        self.reads(world, NOW + 100, rest)
        world.tick(NOW + 160, rest=rest)
        self.assertEqual(world.receipt(world.receipts[0]).state, "prepared")
        world.tick(NOW + 300, rest=rest)
        self.assertEqual(world.receipt(world.receipts[0]).state, "committed")

    def test_the_wait_doubles_and_stops_growing_at_its_longest(self):
        rest = tick_steps.Rest()
        for _ in range(30):
            rest.unchanged("release", 7, ("same",), NOW)
        self.assertTrue(rest.resting("release", 7, ("same",), NOW + tick_steps.HOUR - 1, tick_steps.HOUR))
        self.assertFalse(rest.resting("release", 7, ("same",), NOW + tick_steps.HOUR, tick_steps.HOUR))
        self.assertTrue(rest.resting("release", 7, ("same",), NOW + tick_steps.DAY - 1))
        self.assertFalse(rest.resting("release", 7, ("other",), NOW + 1))
        rest.forget("release", 7)
        self.assertFalse(rest.resting("release", 7, ("same",), NOW + 1))


class RestartTests(unittest.TestCase):
    def reads(self, world, at, rest):
        with OLD_RULE, mock.patch.object(hold_apply, "tags_of", wraps=hold_apply.tags_of) as read:
            world.tick(at, rest=rest)
        return read.call_count

    def test_a_restart_keeps_a_still_held_receipts_wait_and_its_tries(self):
        world = TickWorld(self)
        self.assertEqual(self.reads(world, NOW + 100, tick_steps.Rest()), 1)
        self.assertEqual(self.reads(world, NOW + 160, tick_steps.Rest()), 0)
        self.assertEqual(self.reads(world, NOW + 100 + 2 * tick_steps.FIRST_WAIT + 1, tick_steps.Rest()), 1)
        self.assertEqual(self.reads(world, NOW + 100 + 4 * tick_steps.FIRST_WAIT + 1, tick_steps.Rest()), 0)
        self.assertEqual(self.reads(world, NOW + 100 + 6 * tick_steps.FIRST_WAIT + 2, tick_steps.Rest()), 1)

    def test_a_restart_keeps_the_count_of_polls_so_only_the_fifth_may_hold_it(self):
        world = PollTests.released_unsent(self)
        times = [NOW + 200, NOW + 210, NOW + 400, NOW + 800, NOW + 1600, NOW + 3200, NOW + 6400]
        asked = []
        for at in times:
            asked += PollTests.polls_over(self, world, tick_steps.Rest(), [at])
        self.assertEqual(asked, [(1, False), (1, False), (1, False), (1, False), (1, True), (1, True)])

    def test_a_resolution_that_raised_is_still_tried_last_after_a_restart(self):
        world = TickWorld(self)
        hold_resolutions.resolve(world.world.opened, world.receipts[0], "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        with mock.patch.object(hold_apply, "apply_one", side_effect=ZeroDivisionError("boom")) as tried:
            world.tick(NOW + 100, rest=tick_steps.Rest())
            world.tick(NOW + 130, rest=tick_steps.Rest())
        self.assertEqual(tried.call_count, 1)
        resolution_id = world.world.opened.scalars(select(ManagedHoldResolution.id)).one()
        rest = tick_steps.Rest()
        rest.load(world.world.opened)
        self.assertEqual(rest.failing_last("resolution", [resolution_id, resolution_id + 1]), [resolution_id + 1, resolution_id])

    def test_without_a_remembered_rest_nothing_is_kept_for_a_restart(self):
        world = TickWorld(self)
        self.assertEqual(self.reads(world, NOW + 100, None), 1)
        self.assertEqual(self.reads(world, NOW + 160, tick_steps.Rest()), 1)


class PollTests(unittest.TestCase):
    def released_unsent(self):
        world = TickWorld(self)
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            world.tick(NOW + 100)
        self.assertEqual(offset_release.unsent_due(world.world.opened), world.receipts)
        return world

    def polls_over(self, world, rest, times):
        asked = []

        def pending(*args, polls=managed_metadata.POLLS, last=True, **kwargs):
            asked.append((polls, last))
            return managed_upload.Report("pending", managed_upload.NOT_EXTRACTED)
        with mock.patch.object(managed_metadata, "complete_receipt", pending):
            for at in times:
                world.tick(at, rest=rest)
        return asked

    def test_a_send_waiting_on_immich_polls_once_a_tick_and_only_the_fifth_poll_may_hold_it(self):
        world = self.released_unsent()
        rest = tick_steps.Rest()
        times = [NOW + 200, NOW + 210, NOW + 400, NOW + 800, NOW + 1600, NOW + 3200, NOW + 6400]
        self.assertEqual(self.polls_over(world, rest, times), [(1, False), (1, False), (1, False), (1, False), (1, True), (1, True)])

    def test_without_a_remembered_rest_a_send_polls_five_times_in_one_tick_as_before(self):
        world = self.released_unsent()
        self.assertEqual(self.polls_over(world, None, [NOW + 200, NOW + 210]), [(managed_metadata.POLLS, True)] * 2)

    def test_a_recheck_that_still_differs_is_decided_only_on_its_last_tick(self):
        receipt = ManagedImportReceipt(id=5, asset_id="asset", source_sha1="a" * 40, expected_bytes=10, metadata_hold="mismatch", hold_facts='{"differs": ["offset"]}')
        intended = mock.Mock(kind="IMAGE")
        asset = mock.Mock(sha1="a" * 40, kind="IMAGE", live_video_id=None)
        reader = mock.Mock()
        reader.extracted.return_value = (asset, mock.Mock())
        with mock.patch.object(managed_metadata, "problem", return_value="mismatch"), mock.patch.object(managed_metadata, "differences", return_value='{"differs": ["offset"]}'):
            self.assertIsNone(hold_readback.inspect(reader, receipt, intended, "recheck", lambda seconds: None, polls=1, final=False))
            self.assertEqual(reader.extracted.call_count, 1)
            found = hold_readback.inspect(reader, receipt, intended, "recheck", lambda seconds: None, polls=1, final=True)
        self.assertEqual((found.code, found.hold), ("still_differs", "mismatch"))


class ResolutionRestTests(unittest.TestCase):
    def test_a_hold_resolution_left_unsent_rests_and_its_counts_are_logged_by_action_and_result(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        rest = tick_steps.Rest()
        with mock.patch.object(hold_apply, "send", return_value=False) as sent, mock.patch.object(monitoring, "log", wraps=monitoring.log) as logged:
            world.tick(NOW + 100, rest=rest)
            world.tick(NOW + 130, rest=rest)
            self.assertEqual(sent.call_count, 1)
            world.tick(NOW + 300, rest=rest)
            self.assertEqual(sent.call_count, 2)
        lines = logged_lines(logged, "hold resolutions applied")
        self.assertEqual((lines[0], lines[1]), ({"offset_unsent": 1}, {"resting": 1}))
        row = world.world.opened.scalars(select(ManagedHoldResolution)).one()
        self.assertEqual(row.state, "applied")
        world.tick(NOW + 300 + tick_steps.HOUR, rest=rest)
        self.assertEqual(world.receipt(receipt_id).state, "committed")

    def test_a_resolution_that_raised_is_tried_after_the_others_and_rests(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        rest = tick_steps.Rest()
        with mock.patch.object(hold_apply, "apply_one", side_effect=ZeroDivisionError("boom")) as tried:
            world.tick(NOW + 100, rest=rest)
            world.tick(NOW + 130, rest=rest)
        self.assertEqual(tried.call_count, 1)
        resolution_id = world.world.opened.scalars(select(ManagedHoldResolution.id)).one()
        self.assertEqual(rest.failing_last("resolution", [resolution_id, resolution_id + 1]), [resolution_id + 1, resolution_id])


class KeptQueueTests(unittest.TestCase):
    def kept(self, rest, seconds, receipts=(1, 2, 3, 4), compounds=(7, 8)):
        opened = mock.Mock()
        opened.execute.return_value.scalars.return_value.all.return_value = list(receipts)
        tried = []
        step = tick_steps.Step("kept photos", seconds, Clock(4.0))
        with mock.patch.object(managed_ingest, "send_one", side_effect=lambda *given: tried.append(given[3]) or 0), \
                mock.patch.object(managed_ingest, "kept_compounds", return_value=[mock.Mock(id=number) for number in compounds]), \
                mock.patch.object(managed_ingest, "send_kept_compound", side_effect=lambda *given: tried.append(given[3].id) or 0):
            managed_ingest.send_kept(opened, mock.Mock(), mock.Mock(), NOW, None, step, rest)
        return tried

    def test_a_kept_queue_cut_off_by_its_budget_goes_on_from_there_and_reaches_the_compounds(self):
        rest = tick_steps.Rest()
        self.assertEqual(self.kept(rest, 20.0), [1, 2])
        self.assertEqual(self.kept(rest, 20.0), [7, 8])
        self.assertEqual(self.kept(rest, 20.0), [3, 4])
        self.assertEqual(self.kept(rest, 20.0), [7, 8])
        self.assertEqual(self.kept(rest, 1000.0), [1, 2, 3, 4, 7, 8])
        self.assertEqual(rest.reached, {})

    def test_without_a_remembered_rest_the_kept_queue_starts_from_its_first_receipt(self):
        self.assertEqual(self.kept(None, 20.0), [1, 2])
        self.assertEqual(self.kept(None, 20.0), [1, 2])


class ExportQueueTests(unittest.TestCase):
    def finished(self, rest, seconds):
        tried = []
        step = tick_steps.Step("finish exports", seconds, Clock(4.0))
        opened = mock.Mock()
        opened.get.side_effect = lambda model, number: mock.Mock(id=number)
        with mock.patch.object(finish_export, "ready_exports", return_value=[1, 2, 3, 4]), \
                mock.patch.object(finish_export, "finish", side_effect=lambda *given: tried.append(given[2].id)):
            finish_export.finish_exports(opened, mock.Mock(), NOW, mock.Mock(), step, rest)
        return tried

    def test_exports_cut_off_by_the_budget_are_the_first_finished_on_the_next_tick(self):
        rest = tick_steps.Rest()
        self.assertEqual(self.finished(rest, 20.0), [1, 2])
        self.assertEqual(self.finished(rest, 20.0), [3, 4])
        self.assertEqual(self.finished(rest, 1000.0), [1, 2, 3, 4])
        self.assertEqual(rest.reached, {})


class SameShotQueueTests(unittest.TestCase):
    def sent(self, rest, seconds):
        tried = []
        step = tick_steps.Step("same-shot uploads", seconds, Clock(4.0))
        with mock.patch.object(same_shot_apply, "due", return_value=[]), \
                mock.patch.object(same_shot_apply, "due_compounds", return_value=[(1, 11), (2, 12), (3, 13), (4, 14)]), \
                mock.patch.object(same_shot_apply, "send_compound", side_effect=lambda *given: tried.append(given[3])):
            same_shot_apply.send_released(mock.MagicMock(), mock.Mock(), mock.Mock(), NOW, mock.Mock(), mock.Mock(), step, rest)
        return tried

    def test_same_shot_compounds_cut_off_by_the_budget_are_the_first_sent_on_the_next_tick(self):
        rest = tick_steps.Rest()
        first = self.sent(rest, 20.0)
        second = self.sent(rest, 20.0)
        self.assertEqual((first, sorted(first + second)), ([1, 2], [1, 2, 3, 4]))


class RotationTests(unittest.TestCase):
    def test_a_queue_goes_on_after_the_number_its_budget_stopped_it_at_and_forgets_it_once_through(self):
        rest = tick_steps.Rest()
        self.assertEqual(list(rest.within("any", [1, 2, 3], tick_steps.Step("any", 6.0, Clock(4.0)))), [1])
        self.assertEqual(list(rest.within("any", [1, 2, 3], tick_steps.Step("any", 1000.0, Clock(4.0)))), [2, 3, 1])
        self.assertEqual(rest.reached, {})

    def test_a_queue_stopped_before_its_first_number_keeps_its_place(self):
        rest = tick_steps.Rest()
        rest.stopped_at("any", 2)
        self.assertEqual(list(rest.within("any", [1, 2, 3], tick_steps.Step("any", 0.0, Clock(4.0)))), [])
        self.assertEqual(rest.reached, {"any": 2})


class OffsetQueueTests(unittest.TestCase):
    def applied(self, rest, seconds):
        tried = []
        step = tick_steps.Step("offset releases", seconds, Clock(4.0))
        with mock.patch.object(offset_release, "resting", return_value=set()), mock.patch.object(offset_release, "held_due", return_value=[1, 2, 3]), \
                mock.patch.object(offset_release, "unsent_due", return_value=[7, 8]), mock.patch.object(tick_steps, "receipt_signatures", return_value={}), \
                mock.patch.object(offset_release, "release_one", side_effect=lambda *given, **named: tried.append(given[3]) or "released"), \
                mock.patch.object(offset_release, "resume_one", side_effect=lambda *given: tried.append(given[3]) or "sent"):
            offset_release.apply(mock.MagicMock(), mock.Mock(), mock.Mock(), NOW, mock.Mock(), mock.Mock(), step, rest)
        return tried

    def test_held_photos_that_use_the_budget_let_the_pending_uploads_go_first_on_the_next_tick(self):
        rest = tick_steps.Rest()
        self.assertEqual(self.applied(rest, 20.0), [1, 2])
        self.assertEqual(self.applied(rest, 20.0), [7, 8])
        self.assertEqual(self.applied(rest, 1000.0), [3, 1, 2, 7, 8])


class StepLogTests(unittest.TestCase):
    def test_a_step_logs_its_counts_and_its_slowest_item(self):
        clock = Clock(1.0)
        step = tick_steps.Step("hold resolutions", None, clock)
        for number in (4, 9):
            with step.item(number):
                clock.step = 3.0 if number == 9 else 1.0
        step.count("done", 2)
        fields = step.fields()
        self.assertEqual((fields["considered"], fields["done"], fields["slowest"], fields["slowest_ms"]), (2, 2, 9, 3000))
        self.assertEqual(json.loads(json.dumps(fields))["step"], "hold resolutions")

    def test_the_reconcile_heartbeat_names_its_step_and_person(self):
        doing = heartbeat.Doing()
        self.assertEqual(doing.fields(), {"step": "none"})
        doing.step("backfill", 3)
        self.assertEqual(doing.fields(), {"step": "backfill", "person": 3})
        doing.step(None)
        self.assertEqual(doing.fields(), {"step": "none"})


if __name__ == "__main__":
    unittest.main()
