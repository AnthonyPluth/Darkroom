import json
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import delete

from darkroom.providers import exiftool
from darkroom.storage.models import MediaItem
from tests import exiftool_run
from tests.fixtures import media as fixtures
from tests.import_world import World, built

KEY = "frozen-world-test"


def imported(world):
    export = world.hand_dropped()
    world.run_import(export)
    return export.id


def settled(world):
    state = world.state()
    return {name: state[name] for name in ("tree", "decisions", "items", "reviews", "runs", "alerts", "exports", "summaries")}


class FrozenWorldTests(unittest.TestCase):
    def test_a_restored_world_equals_the_one_built_the_long_way(self):
        fresh = World(self)
        fresh.run_import(fresh.hand_dropped())
        restored, export_id = built(self, KEY, World, imported)
        self.assertEqual(export_id, 1)
        self.assertEqual(settled(restored), settled(fresh))
        self.assertEqual(restored.fake.state.assets, fresh.fake.state.assets)
        self.assertEqual(restored.recorder.sent, fresh.recorder.sent)

    def test_what_one_test_does_to_a_restored_world_is_gone_in_the_next_in_either_order(self):
        first, _ = built(self, KEY, World, imported)
        before = settled(first)
        victim = next(path for path in first.root.rglob("*.JPG"))
        victim.unlink()
        first.opened.execute(delete(MediaItem))
        first.opened.commit()
        first.fake.state.assets.clear()
        first.recorder.sent.append(("changed", "changed"))
        self.assertNotEqual(settled(first), before)
        first.fake.stop()
        first.opened.close()
        first.engine.dispose()
        second, _ = built(self, KEY, World, imported)
        self.assertEqual(settled(second), before)
        self.assertTrue(victim.exists())
        self.assertNotIn(("changed", "changed"), second.recorder.sent)


class ExiftoolRunMemoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.memo = exiftool_run.Memo()

    def photo(self, name, **tags):
        return fixtures.make_jpeg(self.folder / name, taken="2019:07:04 08:30:15", offset="+02:00", make="Apple", **tags)

    def read(self, *paths, memo=True):
        command = [exiftool.executable(), "-j", "-n", "-G1", "-api", "largefilesupport=1", "-fast2", *map(str, paths)]
        run = self.memo.run if memo else exiftool_run.REAL
        return json.loads(run(command).stdout)

    def test_a_memoized_read_equals_the_real_one_for_every_tag_the_app_can_read_and_names_the_path_asked_for(self):
        first, second = self.photo("a.jpg", colour=(1, 2, 3)), self.photo("b.jpg", colour=(1, 2, 3))
        self.read(first)
        asked = self.read(second, first)
        real = self.read(second, first, memo=False)
        ignored = {"System:FileModifyDate", "System:FileAccessDate", "System:FileInodeChangeDate"}
        self.assertEqual([{name: value for name, value in entry.items() if name not in ignored} for entry in asked],
                         [{name: value for name, value in entry.items() if name not in ignored} for entry in real])
        self.assertEqual([entry["SourceFile"] for entry in asked], [str(second), str(first)])

    def test_a_changed_file_is_read_again(self):
        path = self.photo("a.jpg")
        self.assertEqual(self.read(path)[0]["IFD0:Make"], "Apple")
        fixtures.set_tags(path, {"Make": "Pixel"})
        self.assertEqual(self.read(path)[0]["IFD0:Make"], "Pixel")

    def test_a_memoized_sidecar_is_the_one_exiftool_writes(self):
        fields = {"XMP-dc:Description": "A made-up canal"}
        written = []
        for name in ("one.xmp", "two.xmp", "three.xmp"):
            target = self.folder / name
            command = [exiftool.executable(), "-q", "-n", "-o", str(target), *(f"-{key}={value}" for key, value in fields.items())]
            run = exiftool_run.REAL if name == "three.xmp" else self.memo.run
            self.assertEqual(run(command).returncode, 0)
            written.append(target.read_bytes())
        self.assertEqual(written[0], written[1])
        self.assertEqual(written[1], written[2])
