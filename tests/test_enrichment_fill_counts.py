import json
from unittest import mock

from sqlalchemy import select

from darkroom.domain import diagnostics, enrich_gate, exception_breakdowns, managed_enrich
from darkroom.server import jobs
from darkroom.storage import db, secretbox
from darkroom.storage.models import Alert, ManagedEnrichment, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, Person
from tests.privacy import no_leaks
from tests.shared import settings_from
from tests.test_enrichment_default_on import IMPORT_GRANTS, SAM, SAM_KEY, DefaultOnWorld
from tests.test_managed_enrich_plan import ASSET, CANARY, DAY, KEY, NOW, OTHER_DATA, OTHER_SHA1, OWNER, SECOND, SECRET, SHA1, file_dated, settled

UNPROVEN = {"taken_from": "google", "latitude": None, "longitude": None, "place_from": None}
HELD_BREAKDOWN = "enrichment_fill"


class FillCountsWorld(DefaultOnWorld):
    def fill(self):
        with db.session(self.engine) as opened:
            return exception_breakdowns.enrichment_fill(opened, self.settings)

    def counted(self):
        found = {}
        for group in self.fill():
            name = group["fill"] if group["enrichment_state"] is None else (group["fill"], group["enrichment_state"])
            found[name] = found.get(name, 0) + group["count"]
        return found

    def update(self, receipt_id, **values):
        with db.session(self.engine) as opened:
            for name, value in values.items():
                setattr(opened.get(ManagedImportReceipt, receipt_id), name, value)

    def planner_would_plan(self):
        with db.session(self.engine) as opened:
            return sum(bool(managed_enrich.planned_for(candidate)[1]) for person in opened.execute(select(Person)).scalars()
                       for candidate in managed_enrich.candidates_of(opened, person))


class ReasonTests(FillCountsWorld):
    def crowd(self):
        keys = iter(range(1, 100))

        def receipt(*args, **changes):
            return self.receipt(*args, key=f"takeout-entry:{next(keys)}", **changes)

        receipt()
        receipt("not_settled", "duplicate", file_dated())
        receipt("not_settled", "duplicate", file_dated())
        receipt("not_enriched", "duplicate", settled(fills=("place",), capture_tag=True), asset_id=SECOND, sha1=OTHER_SHA1)
        receipt("not_enriched", "duplicate")
        receipt(intended=settled(**UNPROVEN))
        receipt("not_enriched", "created", settled(fills=("place",), capture_tag=True))
        self.update(receipt(), expected_metadata="not json")
        self.update(receipt(), compound_key="backfill-live:1")
        receipt(intended=settled(role="live_still"))
        self.update(receipt(), state="returned", verified_sha1=None, verified_bytes=None, bytes_verified_at=None)
        decided = receipt()
        receipt("mismatch")
        receipt("unusable")
        with db.session(self.engine) as opened:
            opened.add(ManagedHoldResolution(receipt_id=decided, hold="not_settled", action="accept", state="recorded", decided_at=NOW))
            earlier = ManagedImportIntent(person_id=self.person_id, kind="backfill", owner_id=SAM, resource_manifest="{}", created_at=NOW - DAY)
            opened.add(earlier)
            opened.flush()
            self.intent_id = earlier.id
        receipt()

    def test_every_held_photo_is_counted_once_under_the_first_reason_that_leaves_it_alone(self):
        self.crowd()
        self.assertEqual(self.counted(), {"would_be_planned": 4, "nothing_to_plan": 2, "outcome_not_filled": 1, "unreadable_metadata": 1, "live_photo_half": 2,
                                          "not_bytes_verified": 1, "open_decision": 1, "other_immich_owner": 1})
        self.assertEqual(self.planner_would_plan(), 4)
        self.assertIn({"hold": "not_settled", "upload_outcome": "duplicate", "fill": "would_be_planned", "enrichment_state": None, "count": 2}, self.fill())
        self.assertIn({"hold": "not_settled", "upload_outcome": "created", "fill": "would_be_planned", "enrichment_state": None, "count": 1}, self.fill())
        self.assertIn({"hold": "not_enriched", "upload_outcome": "duplicate", "fill": "would_be_planned", "enrichment_state": None, "count": 1}, self.fill())

    def test_every_reason_the_planner_has_is_named_by_the_count(self):
        self.crowd()
        with db.session(self.engine) as opened:
            person = opened.get(Person, self.person_id)
            gates = [reason for reason, _ in managed_enrich.receipt_gates(person)]
        self.assertEqual(set(gates) - set(self.counted()), set())
        self.assertEqual(set(gates) - set(managed_enrich.FILL_REASONS), set())
        self.assertEqual(set(self.counted()) - set(managed_enrich.FILL_REASONS), set())

    def test_the_photos_that_would_be_planned_are_the_ones_the_planner_reads_and_their_state_is_then_told(self):
        self.crowd()
        self.immich_asset()
        self.immich_asset(asset_id=SECOND, data=OTHER_DATA, trashed=True)
        report = self.run_once()
        self.assertEqual((report.planned, report.linked, report.refused, report.reads), (1, 0, 1, 2))
        counted = self.counted()
        self.assertEqual((counted[("already_planned", "planned")], counted[("already_planned", "refused")]), (1, 1))
        self.assertEqual((counted["would_be_planned"], self.planner_would_plan()), (2, 2))

    def test_a_cancelled_plan_no_longer_counts_as_one(self):
        self.immich_asset()
        self.receipt()
        self.run_once()
        with db.session(self.engine) as opened:
            opened.get(ManagedEnrichment, 1).state = "cancelled"
        self.assertEqual((self.counted(), self.planner_would_plan()), ({"would_be_planned": 1}, 1))

    def test_a_person_is_counted_off_paused_without_a_usable_key_or_with_a_key_that_may_not_edit(self):
        self.immich_asset()
        self.receipt()
        for values, reason in (({"managed_enrichment": "off"}, "person_off"), ({"managed_enrichment": "paused"}, "person_paused"),
                               ({"managed_enrichment": None, "immich_api_key_sealed": None}, "no_usable_key"),
                               ({"immich_api_key_sealed": secretbox.seal(KEY, "another")}, "no_usable_key"),
                               ({"immich_api_key_sealed": secretbox.seal("admin-key", SECRET)}, "no_usable_key"),
                               ({"immich_api_key_sealed": secretbox.seal(KEY, SECRET), "immich_user_id": "not-an-id"}, "no_usable_key"),
                               ({"immich_user_id": OWNER}, "would_be_planned")):
            with self.subTest(reason=reason):
                self.change(**values)
                self.assertEqual(self.counted(), {reason: 1})
                self.assertEqual(reason == managed_enrich.WOULD_BE_PLANNED, self.run_once().planned == 1)
        with db.session(self.engine) as opened:
            opened.get(ManagedEnrichment, 1).state = "cancelled"
        self.permit(*IMPORT_GRANTS)
        self.assertEqual(self.send().not_permitted, 1)
        self.assertEqual(self.counted(), {"key_may_not_edit": 1})
        self.permit("asset.update")
        self.assertEqual(self.send(NOW + 300).verified, 1)
        self.assertEqual(self.counted(), {"open_decision": 1})

    def test_each_person_is_judged_on_their_own(self):
        self.receipt()
        with db.session(self.engine) as opened:
            sam = Person(name="Sam", slug="sam", originals_path="sam/originals", google_only_path="sam/google-only", created=NOW, immich_user_id=SAM,
                         immich_api_key_sealed=secretbox.seal(SAM_KEY, SECRET), managed_enrichment="off")
            opened.add(sam)
            opened.flush()
            intent = ManagedImportIntent(person_id=sam.id, kind="backfill", owner_id=SAM, resource_manifest="{}", created_at=NOW - DAY)
            opened.add(intent)
            opened.flush()
            self.intent_id = intent.id
        self.receipt(key="takeout-entry:2")
        self.receipt(key="takeout-entry:3")
        self.assertEqual(self.counted(), {"would_be_planned": 1, "person_off": 2})

    def test_counting_asks_immich_nothing_changes_nothing_and_names_nothing(self):
        self.crowd()
        with db.session(self.engine) as opened:
            before = [(row.id, row.updated_at, row.metadata_hold) for row in opened.execute(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id)).scalars()]
        with no_leaks(self, KEY, CANARY, ASSET, SECOND, OWNER, SHA1, "45.4340123", "2021-03-04", "takeout-entry"):
            with db.session(self.engine) as opened:
                found = diagnostics.exception_counts(opened, self.settings, NOW)[HELD_BREAKDOWN]
                self.assertEqual((list(opened.new), list(opened.dirty)), ([], []))
            print(json.dumps(found))
        self.assertEqual((self.fake.requests(), self.rows(), self.alerts()), ([], [], []))
        self.assertEqual({key for group in found for key in group}, {"hold", "upload_outcome", "fill", "enrichment_state", "count"})
        with db.session(self.engine) as opened:
            after = [(row.id, row.updated_at, row.metadata_hold) for row in opened.execute(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id)).scalars()]
        self.assertEqual(after, before)

    def test_a_key_that_opens_with_another_secret_is_told_as_unusable_and_never_shown(self):
        self.receipt()
        self.settings = settings_from(**{**self.values, "DARKROOM_SECRET_KEY": "another"})
        with no_leaks(self, KEY):
            print(self.fill())
        self.assertEqual(self.counted(), {"no_usable_key": 1})

    def test_without_an_immich_address_nothing_would_be_planned(self):
        self.receipt()
        self.settings = settings_from(**{name: value for name, value in self.values.items() if name != "IMMICH_URL"})
        jobs.plan_enrichment(self.settings, self.engine, NOW)
        self.assertEqual((self.counted(), self.rows()), ({"immich_not_set_up": 1}, []))


class LoggedTests(FillCountsWorld):
    def test_a_key_that_may_not_edit_is_logged_when_its_alert_opens_and_not_on_every_run(self):
        self.permit(*IMPORT_GRANTS)
        self.held()
        with mock.patch.object(jobs.monitoring, "log") as log:
            for number in range(3):
                jobs.plan_enrichment(self.settings, self.engine, NOW + 300 * number)
        [call] = log.call_args_list
        self.assertEqual((call.args, call.kwargs["not_permitted"], call.kwargs["planned"]), (("enrichment ran",), 1, 0))
        with db.session(self.engine) as opened:
            enrich_gate.permission_settled(opened, self.person_id, NOW + 900)
        with mock.patch.object(jobs.monitoring, "log") as log:
            for number in range(2):
                jobs.plan_enrichment(self.settings, self.engine, NOW + 1200 + 300 * number)
        self.assertEqual(log.call_count, 1)
        with db.session(self.engine) as opened:
            self.assertEqual(len(opened.execute(select(Alert)).scalars().all()), 2)

    def test_no_alert_and_so_no_log_when_the_person_was_turned_off_meanwhile(self):
        self.change(managed_enrichment="off")
        with db.session(self.engine) as opened:
            self.assertFalse(enrich_gate.tell_of_permission(opened, self.settings, self.person_id, NOW))
        self.assertEqual(self.alerts(), [])
        self.assertFalse(managed_enrich.Report(not_permitted=1).notable())
        self.assertTrue(managed_enrich.Report(not_permitted=1, permission_alerts=1).notable())
