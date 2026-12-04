import json
from unittest import mock

from sqlalchemy import event
from sqlalchemy.orm import Session

from darkroom.domain import exceptions, holds
from darkroom.server import routes
from darkroom.storage.models import DedupeDecision, ManagedImportIntent, ReviewItem
from tests.privacy import no_leaks
from tests.test_managed_holds import ASSET, CLOCK, COORDINATE, DESCRIPTION, OWNER, HoldsWorld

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

    def test_the_list_never_carries_a_coordinate_a_description_or_an_asset(self):
        self.replies.clear()
        with no_leaks(self, COORDINATE, DESCRIPTION, ASSET, replies=self.replies):
            self.listed()
            self.listed("?grouped=0")
