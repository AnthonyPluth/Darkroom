import json
from unittest import mock

from sqlalchemy import event
from sqlalchemy.orm import Session

from darkroom.domain import backfill, exceptions, holds, immich_catalogue
from darkroom.server import routes
from darkroom.storage.models import (DedupeDecision, Export, ExportPart, ImmichAsset, ManagedAssetVersion, ManagedBackfillItem, ManagedImportIntent, ManagedSameShotHold, MediaItem, Pixel, PixelCopy,
                                     PixelPerson, ReviewItem, TakeoutEntry)
from tests.privacy import no_leaks
from tests.test_managed_holds import ASSET, CLOCK, COORDINATE, DESCRIPTION, OWNER, SHA1, HoldsWorld

ROW_KEYS = {"kind", "id", "type", "state", "person_id", "source", "export_id", "name", "since", "wrong", "next", "retried", "actions", "last_run", "count", "ids"}


class ExceptionsWorld(HoldsWorld):
    def setUp(self):
        super().setUp()
        with Session(self.engine) as opened:
            for number, (person, path, at) in enumerate(((None, "Takeout/generated-review-canary-one.jpg", 20.0), (1, "Takeout/generated-review-canary-two.jpg", 21.0)), 2):
                decision = DedupeDecision(id=number, export_id=1, account_id=1, source_path=path, person_id=person, tier=4, reason="made up", decided_by="auto", decided_at=at)
                opened.add(decision)
                opened.flush()
                opened.add(ReviewItem(id=number, decision_id=decision.id, status="pending"))
            opened.commit()

    def listed(self, query=""):
        status, body = self.call("GET", f"/api/exceptions{query}")
        self.assertEqual(status, 200, body)
        return body

    def held(self, first, count, hold="unknown_offset", intent=1, key="takeout-entry"):
        with Session(self.engine) as opened:
            for number in range(first, first + count):
                self.receipt(opened, number, intent, f"{key}:{number}", hold, CLOCK, "prepared")
            opened.commit()

    def shape(self, body):
        return [(row["kind"], row["id"], row["type"], row["count"]) for row in body["rows"]]


class ExceptionsListTests(ExceptionsWorld):
    def test_the_route_needs_a_signed_in_session(self):
        found = routes.find("GET", "/api/exceptions")
        self.assertIsNotNone(found)
        self.assertEqual(found.auth, "session")

    def test_needs_you_lists_every_hold_and_pending_pair_oldest_first_with_counts(self):
        body = self.listed()
        self.assertEqual(self.shape(body), [("hold", 1, "unknown_offset", 1), ("hold", 2, "not_enriched", 1), ("hold", 3, "unusable", 1), ("hold", 4, "not_settled", 1),
                                            ("hold", 5, "unusable", 1), ("review", 2, "possible_duplicate", 1), ("review", 3, "possible_duplicate", 1)])
        self.assertEqual((body["state"], body["total"], body["grouped"], body["page"]), ("needs_you", 7, True, 0))
        self.assertEqual(body["counts"], {"state": {"needs_you": 7}, "type": {"not_enriched": 1, "not_settled": 1, "possible_duplicate": 2, "unknown_offset": 1, "unusable": 2},
                                          "person": {"1": 5, "2": 1, "none": 1}, "source": {"backfill": 1, "import": 5, "kept": 1}})
        self.assertTrue(all(set(row) == ROW_KEYS for row in body["rows"]))
        first, pair = body["rows"][0], body["rows"][5]
        self.assertEqual(first, {"kind": "hold", "id": 1, "type": "unknown_offset", "state": "needs_you", "person_id": 1, "source": "import", "export_id": 1,
                                 "name": "generated-hold-name-canary-one.jpg", "since": 1.0, "wrong": holds.CAUSES["unknown_offset"], "next": None, "retried": False,
                                 "actions": ["offset", "skip"], "last_run": None, "count": 1, "ids": [1]})
        self.assertEqual(pair, {"kind": "review", "id": 2, "type": "possible_duplicate", "state": "needs_you", "person_id": None, "source": "import", "export_id": 1,
                                "name": "generated-review-canary-one.jpg", "since": 20.0, "wrong": exceptions.REVIEW_CAUSE, "next": None, "retried": False,
                                "actions": ["keep_both"], "last_run": None, "count": 1, "ids": [2]})
        self.assertEqual(self.listed("?state=on_it")["rows"], [])

    def test_a_saved_decision_moves_the_photo_to_darkroom_is_on_it_where_the_holds_list_no_longer_shows_it(self):
        for receipt, body in ((1, {"action": "offset", "offset_minutes": 60}), (2, {"action": "accept"})):
            status, reply = self.call("POST", f"/api/holds/{receipt}/resolve", body)
            self.assertEqual(status, 200, reply)
        self.assertNotIn(1, [row["id"] for row in self.call("GET", "/api/holds")[1]["holds"]])
        on_it = self.listed("?state=on_it")
        self.assertEqual([(row["id"], row["type"], row["state"], row["retried"], row["next"]["step"], row["actions"]) for row in on_it["rows"]],
                         [(1, "decision", "on_it", True, "apply", ["undo"]), (2, "readback", "on_it", True, "read_back", ["undo"])])
        self.assertEqual(on_it["counts"]["state"], {"needs_you": 5, "on_it": 2})
        self.assertEqual([row["id"] for row in self.listed()["rows"] if row["kind"] == "hold"], [3, 4, 5])

    def test_a_skipped_photo_says_it_was_skipped_and_kept_and_can_be_undone_not_that_a_decision_is_being_applied(self):
        status, reply = self.call("POST", "/api/holds/1/resolve", {"action": "skip"})
        self.assertEqual(status, 200, reply)
        row = next(row for row in self.listed("?state=on_it")["rows"] if row["id"] == 1)
        self.assertEqual((row["type"], row["state"], row["wrong"], row["next"], row["actions"]),
                         ("skipped", "on_it", exceptions.SKIPPED_CAUSE, {"step": "kept", "sentence": exceptions.STEPS["kept"], "due_at": None}, ["undo"]))
        self.assertEqual(self.listed("?state=on_it&type=skipped")["total"], 1)
        status, found = self.call("GET", "/api/exceptions/hold/1")
        self.assertEqual((status, found["type"], found["wrong"], found["next"]["step"], found["actions"]), (200, "skipped", exceptions.SKIPPED_CAUSE, "kept", ["undo"]))
        status, reply = self.call("POST", "/api/holds/1/undo")
        self.assertEqual(status, 200, reply)
        self.assertIn(1, [row["id"] for row in self.listed()["rows"] if row["kind"] == "hold"])

    def test_more_than_three_photos_of_one_type_person_and_source_collapse_into_one_row_with_their_ids(self):
        self.held(10, 2)
        body = self.listed("?type=unknown_offset")
        self.assertEqual(self.shape(body), [("hold", 1, "unknown_offset", 1), ("hold", 10, "unknown_offset", 1), ("hold", 11, "unknown_offset", 1)])
        self.held(12, 2)
        grouped = self.listed("?type=unknown_offset")
        self.assertEqual(grouped["rows"], [{"kind": "hold", "id": None, "type": "unknown_offset", "state": "needs_you", "person_id": 1, "source": "import", "export_id": None,
                                            "name": None, "since": 1.0, "wrong": holds.CAUSES["unknown_offset"], "next": None, "retried": False, "actions": [],
                                            "last_run": None, "count": 5, "ids": [1, 10, 11, 12, 13]}])
        self.held(14, 2, intent=3)
        split = self.listed("?type=unknown_offset")
        self.assertEqual([(row["person_id"], row["count"], row["ids"]) for row in split["rows"]], [(1, 5, [1, 10, 11, 12, 13]), (2, 1, [14]), (2, 1, [15])])
        with mock.patch.object(exceptions, "GROUP_IDS", 2):
            self.assertEqual(self.listed("?type=unknown_offset")["rows"][0]["ids"], [1, 10])

    def test_ungrouped_lists_every_photo_one_by_one_a_page_at_a_time(self):
        self.held(10, 5)
        with mock.patch.object(exceptions, "PAGE_SIZE", 4):
            first = self.listed("?grouped=0")
            second = self.listed("?grouped=0&page=1")
            third = self.listed("?grouped=0&page=3")
        self.assertEqual(([row["id"] for row in first["rows"]], [row["id"] for row in second["rows"]], third["rows"]), ([1, 2, 3, 4], [5, 10, 11, 12], []))
        self.assertEqual((first["grouped"], second["page"], second["page_size"], second["total"]), (False, 1, 4, 12))
        self.assertTrue(all(row["count"] == 1 and row["ids"] == [row["id"]] for row in first["rows"] + second["rows"]))

    def test_filters_narrow_the_rows_and_each_facet_is_counted_under_the_others(self):
        imported = self.listed("?source=import&person=1")
        self.assertEqual([(row["kind"], row["id"]) for row in imported["rows"]], [("hold", 1), ("hold", 2), ("review", 3)])
        self.assertEqual((imported["total"], imported["counts"]["type"], imported["counts"]["person"], imported["counts"]["source"]),
                         (3, {"not_enriched": 1, "possible_duplicate": 1, "unknown_offset": 1}, {"1": 3, "2": 1, "none": 1}, {"backfill": 1, "import": 3, "kept": 1}))
        unmatched = self.listed("?person=none")
        self.assertEqual(([(row["kind"], row["id"]) for row in unmatched["rows"]], unmatched["total"]), ([("review", 2)], 1))
        self.assertEqual([row["id"] for row in self.listed("?type=unusable&source=kept")["rows"]], [3])
        self.assertEqual((self.listed("?person=9")["rows"], self.listed("?person=9")["total"]), ([], 0))

    def test_a_bad_query_is_refused_without_naming_any_photo(self):
        replies = []
        with no_leaks(self, "generated-hold-name-canary", "generated-review-canary", replies=replies):
            for query, message in (("state=settled", "state is one of needs_you, on_it"), ("source=other", "source is one of import, kept, backfill, pixel"),
                                   ("person=x", "person must be a whole number"), ("grouped=2", "grouped is one of 0, 1"), ("page=1", "page is only for grouped=0"),
                                   ("grouped=0&page=-1", "page must be a whole number"), ("type=mismatch", f"type is one of {', '.join(exceptions.TYPES)}")):
                with self.subTest(query=query):
                    status, body = self.call("GET", f"/api/exceptions?{query}")
                    replies.append(json.dumps(body).encode())
                    self.assertEqual((status, body), (400, {"error": message}))

    def test_committed_transfer_and_unknown_receipts_and_resolved_pairs_are_not_listed(self):
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_import_receipts SET state = 'committed', committed_at = 4.0, metadata_evidence = '{}', metadata_verified_at = 4.0 WHERE id = 2")
            connection.exec_driver_sql("UPDATE managed_import_receipts SET resource_key = 'part/other', compound_key = 'part/other' WHERE id = 3")
            connection.exec_driver_sql("UPDATE review_items SET status = 'kept_both' WHERE id = 3")
        with Session(self.engine) as opened:
            opened.add(ManagedImportIntent(id=9, person_id=1, export_id=None, kind="transfer", owner_id=OWNER, resource_manifest="{}", created_at=1.0))
            opened.flush()
            self.receipt(opened, 8, 9, "takeout-entry:1", "unusable", {"kind": "trashed"}, "returned")
            opened.commit()
        body = self.listed()
        self.assertEqual([(row["kind"], row["id"]) for row in body["rows"]], [("hold", 1), ("hold", 4), ("hold", 5), ("review", 2)])
        self.assertEqual(body["total"], 4)

    def test_every_listed_row_says_the_same_as_its_detail(self):
        status, reply = self.call("POST", "/api/holds/2/resolve", {"action": "accept"})
        self.assertEqual(status, 200, reply)
        for state in exceptions.STATES:
            for row in self.listed(f"?state={state}&grouped=0")["rows"]:
                if row["kind"] != "hold":
                    continue
                with self.subTest(row=row["id"]):
                    found = self.call("GET", f"/api/exceptions/hold/{row['id']}")[1]
                    self.assertEqual({key: found[key] for key in ROW_KEYS - {"count", "ids"}}, {key: row[key] for key in ROW_KEYS - {"count", "ids"}})

    def test_the_number_of_queries_does_not_grow_with_the_photos_listed(self):
        def counted(query):
            seen = []

            def listener(*arguments):
                seen.append(1)

            event.listen(self.engine, "before_cursor_execute", listener)
            try:
                self.listed(query)
            finally:
                event.remove(self.engine, "before_cursor_execute", listener)
            return len(seen)

        few = (counted(""), counted("?grouped=0"))
        self.held(10, 40)
        self.held(60, 3, key="review")
        self.held(70, 3, intent=2, key="backfill:media-item")
        many = (counted(""), counted("?grouped=0"))
        self.assertEqual(many, few)

    def test_a_count_only_call_past_the_last_page_runs_the_count_query_once_and_no_page_query(self):
        self.held(10, 40)

        def statements(page):
            seen = []

            def listener(connection, cursor, statement, *rest):
                seen.append(statement)

            with Session(self.engine) as opened:
                event.listen(self.engine, "before_cursor_execute", listener)
                try:
                    body = exceptions.listing(opened, exceptions.Wanted("needs_you"), False, page, 100.0)
                finally:
                    event.remove(self.engine, "before_cursor_execute", listener)
            return body, seen

        counted, seen = statements(99_999)
        self.assertEqual((counted["rows"], counted["total"], counted["page"]), ([], 47, 99_999))
        self.assertEqual(len(seen), 1)
        self.assertIn("GROUP BY", seen[0])
        self.assertNotIn("ORDER BY", seen[0])
        with mock.patch.object(exceptions, "PAGE_SIZE", 47):
            self.assertEqual(len(statements(1)[1]), 1)
            self.assertEqual(len(statements(0)[0]["rows"]), 47)
        listed, seen = statements(0)
        self.assertEqual((len(listed["rows"]), listed["total"], listed["counts"]), (47, 47, counted["counts"]))
        self.assertGreater(len(seen), 1)

    def test_the_list_never_carries_a_coordinate_a_description_or_an_asset(self):
        self.replies.clear()
        with no_leaks(self, COORDINATE, DESCRIPTION, ASSET, replies=self.replies):
            self.listed()
            self.listed("?grouped=0")


def capital(reason):
    found = backfill.REASONS[reason]
    return f"{found[:1].upper()}{found[1:]}."


class ExceptionsOfEveryKindWorld(ExceptionsWorld):
    def setUp(self):
        super().setUp()
        with Session(self.engine) as opened:
            opened.get(Export, 1).owner_person_id = 1
            opened.get(Export, 2).status = "expired"
            opened.add(ExportPart(export_id=2, number=1))
            for number, export_id, source in ((2, 1, "takeout"), (3, 2, "takeout"), (4, None, "phone"), (5, None, "phone"), (6, None, "phone"), (7, None, "phone")):
                opened.add(MediaItem(id=number, person_id=1, source=source, path=f"jo/google-only/generated-backfill-canary-{number}.jpg", sha1=SHA1, bytes=5, indexed_at=1.0,
                                     export_id=export_id))
            opened.flush()
            for number, item, reason, receipt, since in ((1, 2, "pending", None, 30.0), (2, 3, "export_unfinished", None, 31.0), (3, 4, "missing", None, 32.0),
                                                         (4, 5, "unusable", 4, 33.0), (5, 6, "same_shot", None, 34.0), (6, 7, "same_shot", 6, 35.0)):
                opened.add(ManagedBackfillItem(id=number, person_id=1, item_id=item, outcome="exception", reason=reason, receipt_id=receipt, checked_at=since, since=since))
            opened.add(Pixel(id=1, name="Phone", google_account_id=1, created=1.0))
            opened.flush()
            opened.add_all([PixelPerson(pixel_id=1, person_id=1), PixelCopy(pixel_id=1, item_id=3, person_id=1, bytes=5, sha1=SHA1, queued_at=1.0)])
            for number, person, item, refusal, checked in ((1, 1, 2, "other_bytes", 40.0), (2, 1, 3, "transferred", 41.0), (3, 2, 4, "changed", 42.0),
                                                           (4, 1, 5, "immich_unavailable", None)):
                opened.add(ImmichAsset(id=number, person_id=person, asset_id=f"asset-{number}", kind="photo", status=immich_catalogue.CATALOGED, sha1=SHA1,
                                       original_item_id=item, seen_at=43.0, pixel_refusal=refusal, pixel_checked_at=checked))
            opened.add_all([TakeoutEntry(id=10, export_id=1, part_number=1, name="Takeout/generated-part-canary-one.jpg", kind="media", bytes=5, crc32=3,
                                         outcome="waiting_sidecar", listed_at=50.0),
                            TakeoutEntry(id=11, export_id=2, part_number=1, name="Takeout/generated-part-canary-two.jpg", kind="media", bytes=5, crc32=4,
                                         outcome="waiting_export", listed_at=51.0)])
            opened.commit()


class ExceptionsOfEveryKindTests(ExceptionsOfEveryKindWorld):
    def test_darkroom_is_on_it_for_retried_backfill_items_pixel_refusals_and_waiting_part_entries(self):
        body = self.listed("?state=on_it")
        self.assertEqual(self.shape(body), [("backfill", 1, "backfill_pending", 1), ("backfill", 5, "backfill_same_shot", 1), ("pixel", 1, "pixel_other_bytes", 1),
                                            ("pixel", 4, "pixel_immich_unavailable", 1), ("part_entry", 10, "waiting_sidecar", 1)])
        self.assertTrue(all(set(row) == ROW_KEYS and row["retried"] and row["actions"] == [] for row in body["rows"]))
        backfilled, pixel, later, part = body["rows"][0], body["rows"][2], body["rows"][3], body["rows"][4]
        self.assertEqual(backfilled, {"kind": "backfill", "id": 1, "type": "backfill_pending", "state": "on_it", "person_id": 1, "source": "backfill", "export_id": 1,
                                      "name": "generated-backfill-canary-2.jpg", "since": 30.0, "wrong": capital("pending"),
                                      "next": {"step": "backfill", "sentence": exceptions.BACKFILL_NEXT, "due_at": None}, "retried": True, "actions": [], "last_run": None,
                                      "count": 1, "ids": [1]})
        self.assertEqual((pixel["source"], pixel["since"], pixel["name"], pixel["wrong"], pixel["next"]),
                         ("pixel", 40.0, "generated-backfill-canary-2.jpg", exceptions.PIXEL_CAUSES["other_bytes"],
                          {"step": "pixel_sweep", "sentence": exceptions.PIXEL_LATER, "due_at": 40.0 + immich_catalogue.RECHECK_SECONDS}))
        self.assertEqual((later["since"], later["next"]), (43.0, {"step": "pixel_sweep", "sentence": exceptions.PIXEL_NEXT, "due_at": None}))
        self.assertEqual(part, {"kind": "part_entry", "id": 10, "type": "waiting_sidecar", "state": "on_it", "person_id": 1, "source": "import", "export_id": 1,
                                "name": "generated-part-canary-one.jpg", "since": 50.0, "wrong": exceptions.PART_ENTRY["waiting_sidecar"][0],
                                "next": {"step": "part_ingest", "sentence": exceptions.PART_ENTRY["waiting_sidecar"][1], "due_at": None}, "retried": True,
                                "actions": [], "last_run": None, "count": 1, "ids": [10]})
        self.assertEqual(body["counts"]["source"], {"backfill": 2, "import": 1, "pixel": 2})

    def test_backfill_items_it_does_not_retry_need_you_and_held_ones_are_listed_as_their_hold(self):
        body = self.listed("?source=backfill")
        self.assertEqual(self.shape(body), [("hold", 4, "not_settled", 1), ("backfill", 2, "backfill_export_unfinished", 1), ("backfill", 3, "backfill_missing", 1),
                                            ("backfill", 6, "backfill_same_shot", 1)])
        expired, missing = body["rows"][1], body["rows"][2]
        self.assertEqual((expired["state"], expired["retried"], expired["next"], expired["export_id"], expired["wrong"]),
                         ("needs_you", False, None, 2, capital("export_unfinished")))
        self.assertEqual((missing["state"], missing["next"]), ("needs_you", None))
        self.assertEqual(body["counts"]["state"], {"needs_you": 4, "on_it": 2})

    def test_a_retried_export_and_a_released_same_shot_hold_put_darkroom_back_on_it(self):
        with Session(self.engine) as opened:
            opened.get(Export, 2).status = "importing"
            opened.add(ManagedSameShotHold(person_id=1, owner_id=OWNER, receipt_id=6, found_at=1.0, candidates="[]", status="upload", resolved_at=2.0))
            opened.commit()
        self.assertEqual([(row["kind"], row["id"]) for row in self.listed("?state=on_it&source=backfill")["rows"]],
                         [("backfill", 1), ("backfill", 2), ("backfill", 5), ("backfill", 6)])
        self.assertIn(("part_entry", 11), [(row["kind"], row["id"]) for row in self.listed("?state=on_it&source=import")["rows"]])

    def test_a_backfill_hold_recorded_without_its_receipt_is_listed_once_as_its_hold(self):
        self.held(8, 1, "unknown_offset", intent=2, key="media-item")
        with Session(self.engine) as opened:
            for number in (8, 9):
                opened.add(MediaItem(id=number, person_id=1, source="phone", path=f"jo/originals/generated-backfill-canary-{number}.jpg", sha1=SHA1, bytes=5, indexed_at=1.0))
            opened.flush()
            opened.add_all([ManagedBackfillItem(id=7, person_id=1, item_id=1, outcome="exception", reason="not_settled", checked_at=36.0, since=36.0),
                            ManagedBackfillItem(id=8, person_id=1, item_id=8, outcome="exception", reason="unknown_offset", checked_at=37.0, since=37.0),
                            ManagedBackfillItem(id=9, person_id=1, item_id=9, outcome="exception", reason="unusable", checked_at=38.0, since=38.0)])
            opened.commit()
        body = self.listed("?source=backfill")
        self.assertEqual([(row["kind"], row["id"], row["type"]) for row in body["rows"]],
                         [("hold", 4, "not_settled"), ("hold", 8, "unknown_offset"), ("backfill", 2, "backfill_export_unfinished"), ("backfill", 3, "backfill_missing"),
                          ("backfill", 6, "backfill_same_shot"), ("backfill", 9, "backfill_unusable")])
        self.assertEqual((body["total"], body["counts"]["type"]["not_settled"], body["counts"]["type"]["unknown_offset"]), (6, 1, 1))

    def test_a_mapped_photo_that_still_has_a_backfill_reason_is_listed(self):
        with Session(self.engine) as opened:
            for number in (10, 11, 12):
                opened.add(MediaItem(id=number, person_id=1, source="phone", path=f"jo/originals/generated-backfill-canary-{number}.jpg", sha1=SHA1, bytes=5, indexed_at=1.0))
            opened.add(ManagedAssetVersion(id=1, person_id=1, owner_id=OWNER, asset_id=ASSET, sha1=SHA1, bytes=5, kind="IMAGE", metadata_snapshot="{}", seen_at=1.0))
            opened.flush()
            opened.add_all([ManagedBackfillItem(id=10, person_id=1, item_id=10, outcome="mapped", reason="no_source_account", version_id=1, checked_at=39.0, since=39.0),
                            ManagedBackfillItem(id=11, person_id=1, item_id=11, outcome="mapped", reason="pixel_refused", version_id=1, checked_at=40.0, since=40.0),
                            PixelCopy(pixel_id=1, item_id=11, person_id=1, bytes=5, sha1=SHA1, queued_at=1.0),
                            ManagedBackfillItem(id=12, person_id=1, item_id=12, outcome="covered", version_id=1, covered_by_item_id=10, motion="covered", checked_at=41.0, since=41.0)])
            opened.commit()
        needs_you = self.listed("?source=backfill&type=backfill_no_source_account")
        self.assertEqual([(row["id"], row["state"], row["next"], row["wrong"]) for row in needs_you["rows"]], [(10, "needs_you", None, capital("no_source_account"))])
        refused = self.listed("?source=backfill&type=backfill_pixel_refused")
        self.assertEqual([(row["id"], row["state"], row["retried"], row["next"]) for row in refused["rows"]], [(11, "needs_you", False, None)])
        self.assertEqual(self.listed("?state=on_it&source=backfill&type=backfill_pixel_refused")["rows"], [])
        self.assertNotIn(12, [row["id"] for row in self.listed("?source=backfill&grouped=0")["rows"] + self.listed("?state=on_it&source=backfill&grouped=0")["rows"]])

    def test_more_than_three_of_one_kind_collapse_with_the_next_step_of_the_kind(self):
        with Session(self.engine) as opened:
            for number in range(20, 24):
                opened.add(TakeoutEntry(id=number, export_id=1, part_number=1, name=f"Takeout/generated-part-canary-{number}.jpg", kind="media", bytes=5, crc32=number,
                                        outcome="waiting_export", listed_at=float(number)))
            opened.commit()
        self.assertEqual(self.listed("?state=on_it&type=waiting_export")["rows"],
                         [{"kind": "part_entry", "id": None, "type": "waiting_export", "state": "on_it", "person_id": 1, "source": "import", "export_id": None, "name": None,
                           "since": 20.0, "wrong": exceptions.PART_ENTRY["waiting_export"][0],
                           "next": {"step": "part_ingest", "sentence": exceptions.PART_ENTRY["waiting_export"][1], "due_at": None}, "retried": True, "actions": [],
                           "last_run": None, "count": 4, "ids": [20, 21, 22, 23]}])

    def test_the_export_filter_keeps_only_the_photos_of_that_export_and_counts_only_them(self):
        kinds = set()
        for state in exceptions.STATES:
            everything = self.listed(f"?state={state}&grouped=0")["rows"]
            for export_id in (1, 2):
                with self.subTest(state=state, export=export_id):
                    body = self.listed(f"?state={state}&grouped=0&export={export_id}")
                    expected = [(row["kind"], row["id"]) for row in everything if row["export_id"] == export_id]
                    kinds.update(kind for kind, _ in expected)
                    self.assertEqual([(row["kind"], row["id"]) for row in body["rows"]], expected)
                    self.assertEqual((body["total"], sum(body["counts"]["type"].values())), (len(expected), len(expected)))
        self.assertEqual(kinds, set(exceptions.KINDS))
        duplicates = self.listed("?type=possible_duplicate&export=1")
        self.assertEqual(([(row["kind"], row["id"]) for row in duplicates["rows"]], duplicates["counts"]["state"]), ([("review", 2), ("review", 3)], {"needs_you": 2}))
        self.assertEqual((self.listed("?type=possible_duplicate&export=2")["total"], self.listed("?export=9")["rows"]), (0, []))
        status, body = self.call("GET", "/api/exceptions?export=x")
        self.assertEqual((status, body), (400, {"error": "export must be a whole number"}))

    def test_every_kind_keeps_the_number_of_queries_constant_and_names_no_coordinate(self):
        def counted(query):
            seen = []

            def listener(*arguments):
                seen.append(1)

            event.listen(self.engine, "before_cursor_execute", listener)
            try:
                self.listed(query)
            finally:
                event.remove(self.engine, "before_cursor_execute", listener)
            return len(seen)

        queries = ("?state=on_it", "?state=on_it&grouped=0", "?grouped=0")
        few = [counted(query) for query in queries]
        with Session(self.engine) as opened:
            for number in range(100, 130):
                opened.add(MediaItem(id=number, person_id=1, source="phone", path=f"jo/originals/{number}.jpg", sha1=SHA1, bytes=5, indexed_at=1.0))
                opened.flush()
                opened.add(ManagedBackfillItem(id=number, person_id=1, item_id=number, outcome="exception", reason="pending" if number % 2 else "missing", checked_at=1.0,
                                               since=60.0))
                opened.add(ImmichAsset(id=number, person_id=1, asset_id=f"more-{number}", kind="photo", status="stored", sha1=SHA1, original_item_id=number, seen_at=61.0,
                                       pixel_refusal="pixel_skipped"))
            opened.commit()
        self.assertEqual([counted(query) for query in queries], few)
        self.replies.clear()
        with no_leaks(self, COORDINATE, DESCRIPTION, ASSET, replies=self.replies):
            for query in queries:
                self.listed(query)
