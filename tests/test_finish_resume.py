import contextlib
import dataclasses
import unittest
from unittest import mock

from sqlalchemy import select

from darkroom.domain.ingest import finish_export, finish_progress, part_ingest, part_reader, run
from darkroom.storage.models import Export, ImportRun, TakeoutEntry
from tests.import_world import NOW
from tests.test_finish_export import SUMMARY, FinishWorld
from tests.test_managed_ingest import ManagedWorld
from tests.test_part_ingest import Crash, recording_writes


def held_scenario(world):
    def build(builder):
        for number in range(5):
            builder.without_extension(f"IMG_71{number}", ".JPG", part=0)
        for number in range(3):
            builder.photo(f"IMG_72{number}.JPG", form=None, part=number % 2)
        for number in range(2):
            exact = builder.image_bytes(".JPG")
            world.original("jo", f"IMG_73{number}.JPG", exact)
            builder.add(f"IMG_73{number}.JPG", exact, "Photos from 2019", 0, None, None, (46.0, 11.0), "a provisional description", sidecar_name=f"IMG_73{number}.json")
        builder.photo("IMG_7400.JPG", gps=(47.0, 12.0), part=0, sidecar_part=1)

    return build


class Work:
    def __init__(self):
        self.measured = []
        self.sidecars = []
        self.reads = []
        self.saved = set()
        self.unsaved = []
        self.commits = 0
        self.phases = []


class Hook:
    def __init__(self, world, work, target):
        self.world, self.work, self.target = world, work, target

    def __call__(self):
        work = self.work
        work.commits += 1
        work.phases.append(self.world.opened.execute(select(ImportRun.phase)).scalars().first())
        if work.commits == self.target:
            work.unsaved.clear()
            raise Crash
        work.saved.update(work.unsaved)
        work.unsaved.clear()


@contextlib.contextmanager
def watching(world, work, target=None):
    real_batches, real_measure, real_state = finish_export.Finish.measure_in_batches, part_ingest.Ingest.measure, part_ingest.Ingest.sidecar_state
    real_write = finish_progress.FinishProgress.write
    inside = [False]
    hook = Hook(world, work, target)

    def batches(self, units, restore):
        inside[0] = True
        try:
            return real_batches(self, units, restore)
        finally:
            inside[0] = False

    def measure(self, targets):
        if inside[0]:
            ids = [each.entry.id for each in targets]
            work.measured.extend(ids)
            work.unsaved.extend(ids)
        return real_measure(self, targets)

    def state(self, entry):
        work.sidecars.append(entry.id)
        return real_state(self, entry)

    def write(self):
        hook()
        return real_write(self)

    real_read = world.tools.read

    def read(files):
        work.reads.extend(str(each) for each in files)
        return real_read(files)

    world.tools = dataclasses.replace(world.tools, read=read)
    try:
        with (mock.patch.object(finish_export.Finish, "measure_in_batches", batches), mock.patch.object(part_ingest.Ingest, "measure", measure),
              mock.patch.object(part_ingest.Ingest, "sidecar_state", state), mock.patch.object(finish_progress.FinishProgress, "write", write),
              mock.patch.object(finish_export, "COMMIT_HOOK", hook), mock.patch.object(part_reader, "BATCH_FILES", 1),
              mock.patch.object(finish_export, "ROWS_AT_A_TIME", 1)):
            yield
    finally:
        world.tools = dataclasses.replace(world.tools, read=real_read)


def dying_after(count):
    real, calls = part_ingest.Ingest.sidecar_state, [0]

    def dying(self, entry):
        calls[0] += 1
        if calls[0] > count:
            raise Crash
        return real(self, entry)

    return mock.patch.object(part_ingest.Ingest, "sidecar_state", dying)


def one_per_kind(phases):
    chosen = set()
    for phase in dict.fromkeys(phases):
        indexes = [number for number, each in enumerate(phases, start=1) if each == phase]
        chosen.update({indexes[0], indexes[-1]})
    return sorted(chosen)


class ResumeTests(unittest.TestCase):
    def ready(self):
        world = FinishWorld(self)
        export = world.create(held_scenario(world), parts=2)
        world.ingest_all(export, (1, 2))
        return world, export

    def uninterrupted(self):
        world, export = self.ready()
        work = Work()
        with watching(world, work):
            world.finish(export)
        return work, world.comparable(), world.run_row(), world.import_done()

    def crashed(self, target):
        world, export = self.ready()
        before = Work()
        with watching(world, before, target), recording_writes(written := []), self.assertRaises(Crash):
            world.finish(export)
        world.opened.rollback()
        return world, export, before, written

    def test_a_finish_with_held_entries_measures_each_once_reads_each_sidecar_once_and_commits_in_every_phase(self):
        work, _, _, _ = self.uninterrupted()
        self.assertEqual((len(work.measured), len(set(work.measured))), (8, 8))
        self.assertEqual(len(work.sidecars), 8)
        self.assertLessEqual({"fill_pending", "measure", "decide", "sidecars"}, set(work.phases))

    def test_a_crash_at_any_kind_of_commit_resumes_to_the_uninterrupted_result_without_measuring_a_saved_entry_again(self):
        total, expected, counts, done = self.uninterrupted()
        for target in one_per_kind(total.phases):
            with self.subTest(commit=target, phase=total.phases[target - 1]):
                world, export, before, written = self.crashed(target)
                self.assertNotEqual(world.opened.get(Export, export.id).status, "imported")
                after, resumed = Work(), []
                with watching(world, after), recording_writes(resumed):
                    world.finish(export)
                self.assertEqual(set(after.measured) & before.saved, set())
                self.assertEqual(set(written) & set(resumed), set())
                self.assertEqual(world.comparable(), expected)
                self.assertEqual(world.run_row(), counts)
                self.assertEqual(world.import_done(), done)
                self.assertEqual(world.count(ImportRun), 1)
                self.assertEqual(world.sent(SUMMARY), 1)

    def test_a_resume_after_the_measuring_is_saved_measures_nothing_and_a_resume_during_it_measures_only_the_rest(self):
        total, _, _, _ = self.uninterrupted()
        measuring = [number for number, phase in enumerate(total.phases, start=1) if phase == "measure"]
        self.assertGreaterEqual(len(measuring), 3)
        world, export, before, _ = self.crashed(measuring[-1] + 1)
        self.assertGreater(len(before.saved), 3)
        after = Work()
        with watching(world, after):
            world.finish(export)
        self.assertEqual(sorted(set(after.measured)), sorted(set(total.measured) - before.saved))
        self.assertEqual(len(after.measured), len(set(after.measured)))

    def test_a_crash_while_the_sidecars_are_counted_resumes_with_the_ones_not_counted_yet(self):
        total, expected, counts, done = self.uninterrupted()
        self.assertEqual(len(total.sidecars), 8)
        for crash_after in range(0, 8):
            with self.subTest(counted=crash_after):
                world, export = self.ready()
                with watching(world, Work()), dying_after(crash_after), self.assertRaises(Crash):
                    world.finish(export)
                world.opened.rollback()
                after = Work()
                with watching(world, after):
                    world.finish(export)
                self.assertEqual(len(after.sidecars), 8 - crash_after)
                self.assertEqual(world.comparable(), expected)
                self.assertEqual(world.run_row(), counts)
                self.assertEqual(world.import_done(), done)

    def test_a_cursor_past_the_end_of_the_list_counts_every_sidecar_again(self):
        _, expected, counts, _ = self.uninterrupted()
        world, export = self.ready()
        with watching(world, Work()), dying_after(3), self.assertRaises(Crash):
            world.finish(export)
        world.opened.rollback()
        row = world.opened.execute(select(ImportRun)).scalar_one()
        self.assertEqual(row.sidecars_checked, 3)
        row.sidecars_checked, row.sidecars_unreadable = 50, 9
        world.opened.commit()
        after = Work()
        with watching(world, after):
            world.finish(export)
        self.assertEqual(len(after.sidecars), 8)
        self.assertEqual((world.comparable(), world.run_row()), (expected, counts))

    def test_an_entry_whose_measurement_failed_is_not_marked_measured_and_the_others_carry_the_runs_mark(self):
        world, export = self.ready()
        real, marks = part_ingest.Ingest.fields_from, []

        def broken(self, target, opened_path, tags, decoded):
            if target.entry.name.endswith("IMG_720.JPG"):
                raise RuntimeError("the file could not be read")
            return real(self, target, opened_path, tags, decoded)

        real_canonicalise = finish_export.Finish.canonicalise

        def looking(self, canon):
            self.opened.flush()
            rows = self.opened.execute(select(TakeoutEntry.name, TakeoutEntry.measured_run_id).where(TakeoutEntry.measured_run_id.is_not(None))).all()
            marks.extend(rows)
            return real_canonicalise(self, canon)

        with mock.patch.object(part_ingest.Ingest, "fields_from", broken), mock.patch.object(finish_export.Finish, "canonicalise", looking):
            world.finish(export)
        self.assertEqual(world.entry("Photos from 2019/IMG_720.JPG").outcome, "failed")
        self.assertEqual(len(marks), 7)
        self.assertEqual({run_id for _, run_id in marks}, {world.opened.execute(select(ImportRun.id)).scalar_one()})
        self.assertNotIn("Photos from 2019/IMG_720.JPG", {name.removeprefix("Takeout/Google Photos/") for name, _ in marks})

    def test_a_finished_finish_leaves_no_marker_and_no_cursor_behind(self):
        world, export = self.ready()
        world.finish(export)
        self.assertEqual(world.opened.execute(select(TakeoutEntry.id).where(TakeoutEntry.measured_run_id.is_not(None))).scalars().all(), [])
        self.assertIsNone(world.opened.execute(select(ImportRun.sidecars_checked)).scalar_one())


class UploadResumeTests(unittest.TestCase):
    def test_a_finish_resumed_after_its_uploads_sends_and_streams_no_committed_item_again(self):
        world = ManagedWorld(self)
        export = world.create(world.scenario)
        world.ingest_all(export)
        streamed, real = [], part_ingest.Ingest.scratch_of

        def recording(self, entry):
            streamed.append(entry.name.rsplit("/", 1)[-1])
            return real(self, entry)

        export_id = export.id
        with mock.patch.object(part_ingest.Ingest, "scratch_of", recording), mock.patch.object(run, "stage_count", side_effect=Crash), self.assertRaises(Crash):
            world.finish(export)
        world.reopen()
        committed = {name for name, (state, _, _) in world.receipts().items() if state == "committed"}
        self.assertEqual(committed, {"IMG_2001.JPG", "IMG_2002.JPG"})
        self.assertLessEqual(committed, set(streamed))
        sent, streamed[:] = world.fake.requests().count(("POST", "/api/assets")), []
        with mock.patch.object(part_ingest.Ingest, "scratch_of", recording):
            world.finish(world.opened.get(Export, export_id), at=NOW + 10)
        self.assertEqual(world.fake.requests().count(("POST", "/api/assets")), sent)
        self.assertEqual(committed & set(streamed), set())
        self.assertEqual(world.status(world.opened.get(Export, export_id)), ("imported", "done"))
        twin = ManagedWorld(self)
        self.assertEqual(world.result(world.opened.get(Export, export_id)), twin.result(twin.run_managed()))
