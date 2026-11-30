import dataclasses
import unittest

from sqlalchemy import select

from darkroom.domain import managed_switch, managed_switch_command
from darkroom.domain.ingest import part_ingest
from darkroom.storage import secretbox
from darkroom.storage.models import Alert, ExportPart, ManagedImportIntent
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_managed_ingest import KEY, OWNER, SECRET, ManagedWorld
from tests.test_managed_switch import photo_in

CANARY = "IMG_2001.JPG"


class AlwaysOnWorld(ManagedWorld):
    def __init__(self, test, **kept):
        super().__init__(test, **kept)
        self.settings = dataclasses.replace(self.settings, pixel_immich_source=True)

    def bind(self, user, key):
        jo = self.jo()
        jo.immich_user_id = OWNER if user else None
        jo.immich_api_key_sealed = secretbox.seal(KEY, SECRET) if key else None
        self.opened.commit()

    def set_state(self, state):
        jo = self.jo()
        jo.managed_imports, jo.managed_imports_since = state, None if state is None else NOW
        self.opened.commit()

    def state(self):
        return self.jo().managed_imports

    def tick(self, at=NOW):
        managed_switch_command.enable_waiting(self.opened, self.settings, at)
        for person in managed_switch.pausing(self.opened):
            managed_switch.advance(self.opened, self.settings, person, at)
        part_ingest.run_queued(self.opened, self.settings, at)

    def uploads(self):
        return [request for request in self.fake.requests() if request == ("POST", "/api/assets")]

    def intents(self, export):
        self.opened.expire_all()
        return self.opened.execute(select(ManagedImportIntent).where(ManagedImportIntent.export_id == export.id)).scalars().all()

    def parts(self, export):
        self.opened.expire_all()
        return sorted(row.ingest_state for row in self.opened.execute(select(ExportPart).where(ExportPart.export_id == export.id)).scalars())

    def old_export_in_flight(self):
        old = self.create(photo_in(0), parts=2, google_id="google-old")
        self.ingest(old, 1)
        return old


MANAGED, OLD, WAITS = "managed", "old", "waits"
ROWS = (
    ("not_ready, binding valid, nothing in flight", None, True, True, False, "on", MANAGED),
    ("not_ready, binding valid, an old-way export in flight", None, True, True, True, "pausing", WAITS),
    ("not_ready, no Immich user", None, False, True, False, None, OLD),
    ("not_ready, no key", None, True, False, False, None, OLD),
    ("not_ready, nothing bound", None, False, False, False, None, OLD),
    ("not_ready, nothing bound, an old-way export in flight", None, False, False, True, None, OLD),
    ("pausing, binding valid, nothing in flight", "pausing", True, True, False, "on", MANAGED),
    ("pausing, binding valid, an old-way export in flight", "pausing", True, True, True, "pausing", WAITS),
    ("pausing, key lost", "pausing", True, False, False, "pausing", WAITS),
    ("on, binding valid", "on", True, True, False, "on", MANAGED),
    ("on, Immich user lost", "on", False, True, False, "on", WAITS),
)


class FreshExportTests(unittest.TestCase):
    def test_every_state_of_the_removed_switch_and_the_prerequisites_goes_one_way(self):
        for label, state, user, key, in_flight, after, route in ROWS:
            with self.subTest(label), no_leaks(self, KEY, SECRET):
                world = AlwaysOnWorld(self, state=None)
                world.bind(user, key)
                old = world.old_export_in_flight() if in_flight else None
                world.set_state(state)
                export = world.create(world.scenario, parts=3, google_id="google-new")
                world.tick()
                self.assertEqual(world.state(), after)
                intents = world.intents(export)
                if route == MANAGED:
                    self.assertEqual([row.kind for row in intents], ["import"])
                    self.assertEqual(world.google_only(), set())
                    world.finish(export)
                    self.assertEqual(world.status(export), ("imported", "done"))
                    self.assertTrue(world.assets())
                    self.assertEqual(world.google_only(), set())
                elif route == OLD:
                    self.assertEqual(intents, [])
                    if not in_flight:
                        self.assertEqual(world.parts(export), ["ingested"] * 3)
                        self.assertTrue(world.google_only())
                    self.assertEqual((world.uploads(), world.assets()), ([], []))
                else:
                    self.assertEqual((intents, world.parts(export)), ([], ["queued"] * 3))
                    self.assertEqual((world.uploads(), world.assets()), ([], []))
                if not (user and key):
                    self.assertEqual((world.uploads(), world.assets()), ([], []))
                if old is not None:
                    self.assertEqual(world.intents(old), [])

    def test_a_person_whose_old_way_export_finishes_while_pausing_goes_on_and_the_waiting_export_goes_to_immich(self):
        world = AlwaysOnWorld(self, state=None)
        old = world.old_export_in_flight()
        export = world.create(world.scenario, parts=3, google_id="google-new")
        world.tick()
        self.assertEqual((world.state(), world.intents(export), world.jo().managed_switch_waiting), ("pausing", [], "old_way_export"))
        world.ingest(old, 2)
        world.finish(old)
        world.tick(at=NOW + 60)
        self.assertEqual((world.state(), [row.kind for row in world.intents(export)], world.intents(old)), ("on", ["import"], []))
        self.assertEqual(world.status(old), ("imported", "done"))

    def test_a_person_with_no_valid_binding_is_never_sent_to_whatever_the_tick_does_over_many_ticks(self):
        for user, key in ((False, False), (True, False), (False, True)):
            with self.subTest(user=user, key=key), no_leaks(self, KEY, SECRET, CANARY):
                world = AlwaysOnWorld(self, state=None)
                world.bind(user, key)
                export = world.create(world.scenario, parts=3, google_id="google-new")
                for number in range(3):
                    world.tick(at=NOW + number * 600)
                world.finish(export)
                self.assertEqual((world.state(), world.jo().managed_switch_waiting), (None, "no_key"))
                self.assertEqual((world.intents(export), world.uploads(), world.assets()), ([], [], []))

    def test_a_key_immich_refuses_leaves_the_export_on_the_old_way_and_nothing_is_sent(self):
        world = AlwaysOnWorld(self, state=None)
        world.fake.mode("401")
        export = world.create(world.scenario, parts=3, google_id="google-new")
        world.tick()
        self.assertEqual((world.state(), world.jo().managed_switch_waiting, world.intents(export), world.uploads()), (None, "key_refused", [], []))

    def test_an_on_person_who_lost_the_user_waits_with_an_alert_and_is_never_sent_to(self):
        world = AlwaysOnWorld(self, state="on")
        world.bind(False, True)
        export = world.create(world.scenario, parts=3, google_id="google-new")
        world.tick()
        world.tick(at=NOW + 600)
        self.assertEqual((world.parts(export), world.intents(export), world.uploads(), world.google_only()), (["queued"] * 3, [], [], set()))
        self.assertEqual([row.kind for row in world.opened.execute(select(Alert)).scalars()], ["managed_no_user"])
        facts = managed_switch_command.facts(world.opened, world.settings, world.jo())
        self.assertEqual((facts.state, facts.key_saved, facts.waiting.code), ("on", False, "no_key"))

    def test_a_state_the_removed_switch_could_have_left_is_never_written_again(self):
        world = AlwaysOnWorld(self, state="stopped")
        export = world.create(world.scenario, parts=3, google_id="google-new")
        world.tick()
        self.assertEqual((world.state(), world.intents(export), world.parts(export)), ("stopped", [], ["queued"] * 3))
        self.assertEqual(managed_switch.state_of(world.jo()), None)


if __name__ == "__main__":
    unittest.main()
