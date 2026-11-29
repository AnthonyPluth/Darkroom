import unittest

from sqlalchemy import delete

from darkroom.storage.models import MediaItem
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
