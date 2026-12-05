import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import managed_switch, review
from darkroom.domain.ingest import cleanup, place, run
from darkroom.providers import exiftool
from darkroom.server import auth, routes
from darkroom.server.common import Principal
from darkroom.server.api import review as review_api
from darkroom.storage import paths
from darkroom.storage.models import DedupeDecision, Event, Export, MediaItem, Person, ReviewItem, User
from tests.fixtures import media as fixtures
from tests.import_world import NOW, sha1_of, tree
from tests.privacy import no_leaks
from tests.review_world import GOOGLE_ONLY_NAME, PAIR_NAME, ReviewCase, failing_commit

DAY = 24 * 3600.0
ROUTES = (
    ("GET", "/api/review"), ("GET", "/api/review/{id}"), ("GET", "/api/review/{id}/thumb/{side}"), ("POST", "/api/review/{id}/resolve"),
    ("POST", "/api/review/{id}/undo"), ("GET", "/api/decisions"), ("POST", "/api/decisions/{id}/reverse"), ("GET", "/api/media"),
    ("POST", "/api/media/{id}/reassign"),
)


class ReviewQueueTests(ReviewCase):
    def test_the_routes_need_a_signed_in_session(self):
        for method, path in ROUTES:
            with self.subTest(route=path):
                found = routes.find(method, path.replace("{id}", "1").replace("{side}", "library"))
                self.assertIsNotNone(found)
                self.assertEqual(found.auth, "session")

    def test_the_queue_lists_the_pending_pair(self):
        status, body = self.call("GET", "/api/review?status=pending")
        self.assertEqual(status, 200)
        self.assertEqual(body["pending"], 1)
        (listed,) = body["reviews"]
        self.assertEqual({key: listed[key] for key in ("status", "tier", "name", "library_name", "resolved_at", "undo_until", "kept_item_id")},
                         {"status": "pending", "tier": 4, "name": PAIR_NAME, "library_name": PAIR_NAME, "resolved_at": None, "undo_until": None,
                          "kept_item_id": None})
        self.assertFalse(listed["kept_in_immich"])
        self.assertEqual(self.call("GET", "/api/review?status=kept_both"), (200, {"reviews": [], "pending": 1, "before": 0}))
        self.assertEqual(self.call("GET", "/api/review")[1]["reviews"], [listed])

    def test_the_pending_queue_pages_on_from_the_last_pair_seen(self):
        pair = self.pending().id
        self.assertEqual(self.call("GET", f"/api/review?status=pending&after={pair}"), (200, {"reviews": [], "pending": 1, "before": 1}))
        status, body = self.call("GET", f"/api/review?status=pending&after={pair - 1}")
        self.assertEqual((status, [listed["id"] for listed in body["reviews"]], body["before"]), (200, [pair], 0))
        for query, message in (("status=kept_both&after=1", "after is only for status=pending"), ("after=1", "after is only for status=pending"),
                               ("status=pending&after=x", "after must be a whole number")):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", f"/api/review?{query}"), (400, {"error": message}))

    def queue(self, query):
        status, body = self.call("GET", f"/api/review?{query}")
        return status, [row["id"] for row in body["reviews"]], body["pending"], body["before"]

    def pair_in_another_export(self, status="pending", resolved_at=None):
        first = self.decision_of(PAIR_NAME)
        opened = self.opened
        other = Export(account_id=self.world.account, kind="incremental", status="imported")
        opened.add(other)
        opened.flush()
        decision = DedupeDecision(export_id=other.id, account_id=self.world.account, source_path="other/IMG.JPG", person_id=first.person_id,
                                  matched_item_id=first.matched_item_id, tier=4, reason="perceptual distance 2", decided_by="auto", decided_at=2.0)
        opened.add(decision)
        opened.flush()
        later = ReviewItem(decision_id=decision.id, status=status, resolved_at=resolved_at)
        opened.add(later)
        opened.commit()
        return other.id, later.id

    def kept_pairs(self, export_id, times):
        first = self.decision_of(PAIR_NAME)
        opened = self.opened
        found = []
        for number, resolved_at in enumerate(times):
            decision = DedupeDecision(export_id=export_id, account_id=self.world.account, source_path=f"kept-{export_id}-{number}/IMG.JPG", person_id=first.person_id,
                                      matched_item_id=first.matched_item_id, tier=4, reason="perceptual distance 2", decided_by="auto", decided_at=2.0)
            opened.add(decision)
            opened.flush()
            row = ReviewItem(decision_id=decision.id, status="kept_both", resolved_at=resolved_at)
            opened.add(row)
            opened.flush()
            found.append(row.id)
        opened.commit()
        return found

    def test_the_undo_window_of_one_export_sets_how_many_of_its_past_decisions_are_listed(self):
        other, _ = self.pair_in_another_export("undone", NOW)
        old = NOW - review.UNDO_WINDOW - 10
        mine = self.kept_pairs(self.export.id, (NOW - 1, old, old - 1))
        theirs = self.kept_pairs(other, (NOW - 2, NOW - 3, NOW - 4))
        with mock.patch.object(review_api, "now", lambda: NOW), mock.patch.object(review, "LIST_LIMIT", 0):
            self.assertEqual(self.queue(f"status=kept_both&export={self.export.id}")[1], mine[:1])
            self.assertEqual(self.queue(f"status=kept_both&export={other}")[1], theirs)
            self.assertEqual(self.queue("status=kept_both")[1], [mine[0], *theirs])
        with mock.patch.object(review_api, "now", lambda: NOW), mock.patch.object(review, "LIST_LIMIT", 2):
            self.assertEqual(self.queue(f"status=kept_both&export={self.export.id}")[1], mine[:2])

    def test_the_pending_queue_of_one_export_lists_counts_and_pages_only_that_export(self):
        pair = self.pending().id
        other, later = self.pair_in_another_export()
        self.assertEqual(self.queue("status=pending"), (200, [pair, later], 2, 0))
        self.assertEqual(self.queue(f"status=pending&export={self.export.id}"), (200, [pair], 1, 0))
        self.assertEqual(self.queue(f"status=pending&export={other}"), (200, [later], 1, 0))
        self.assertEqual(self.queue(f"status=pending&export={other}&after={pair}"), (200, [later], 1, 0))
        self.assertEqual(self.queue(f"status=pending&export={self.export.id}&after={pair}"), (200, [], 1, 1))
        self.assertEqual(self.call("GET", "/api/review?status=pending&export=x"), (400, {"error": "export must be a whole number"}))

    def test_past_decisions_of_one_export_list_only_that_export_and_count_its_pending_pairs(self):
        pair = self.pending()
        other, later = self.pair_in_another_export("kept_both", NOW)
        opened = self.opened
        opened.get(ReviewItem, pair.id).status, opened.get(ReviewItem, pair.id).resolved_at = "kept_both", NOW - 1
        opened.commit()
        with mock.patch.object(review_api, "now", lambda: NOW):
            self.assertEqual(self.queue("status=kept_both")[1], [later, pair.id])
            for status in ("kept_both", None):
                with self.subTest(status=status):
                    asked = "" if status is None else f"status={status}&"
                    self.assertEqual(self.queue(f"{asked}export={self.export.id}"), (200, [pair.id], 0, 0))
                    self.assertEqual(self.queue(f"{asked}export={other}"), (200, [later], 0, 0))
        self.assertEqual(self.call("GET", f"/api/review?status=kept_both&export={other}&after=1"), (400, {"error": "after is only for status=pending"}))

    def test_an_unknown_status_is_refused(self):
        self.assertEqual(self.call("GET", "/api/review?status=gone"), (400, {"error": "status is one of pending, kept_both, skipped, undone"}))

    def test_a_pair_shows_both_sides_with_paths_relative_to_the_person(self):
        status, body = self.call("GET", f"/api/review/{self.pending().id}")
        self.assertEqual(status, 200)
        library, exported = body["library"], body["export"]
        self.assertEqual((library["path"], library["source"], library["make"], library["model"], library["width"], library["height"]),
                         (f"originals/{PAIR_NAME}", "phone", "Apple", "iPhone 11", 64, 48))
        self.assertEqual(library["captured_local"], "2019-08-01T10:00:00")
        self.assertEqual((exported["held"], exported["name"], exported["captured_local"], exported["make"]),
                         (True, PAIR_NAME, "2019-08-01T10:00:01", "Apple"))
        self.assertEqual(exported["path"], f"Takeout/Google Photos/Photos from 2019/{PAIR_NAME}")
        self.assertEqual(exported["bytes"], self.hold().stat().st_size)
        self.assertIsInstance(body["phash_distance"], int)
        self.assertEqual([person["name"] for person in body["served_people"]], ["Jo", "Sam"])
        self.assertEqual(body["default_person_id"], self.world.ids["jo"])

    def test_a_missing_pair_is_404(self):
        for path in ("/api/review/999", "/api/review/x", "/api/review/999/thumb/library"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path)[0], 404)
        for path in ("/api/review/999/resolve", "/api/review/999/undo", "/api/review/x/undo"):
            with self.subTest(path=path):
                self.assertEqual(self.call("POST", path, {"action": "keep_both"}), (404, {"error": "no such review item"}))

    def test_a_pair_whose_hold_is_gone_shows_the_export_side_unheld(self):
        self.hold().unlink()
        exported = self.call("GET", f"/api/review/{self.pending().id}")[1]["export"]
        self.assertEqual((exported["held"], exported["bytes"], exported["name"]), (False, None, PAIR_NAME))


class ResolveTests(ReviewCase):
    def test_old_way_keep_both_and_undo_refuse_before_any_file_changes(self):
        review_id = self.pending().id
        opened = self.world.opened
        person = opened.get(Person, self.world.ids["jo"])
        person.managed_imports = "on"
        opened.commit()
        before = self.tree()
        request = ("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
        self.assertEqual(self.call(*request), (409, {"error": managed_switch.REFUSED}))
        self.assertEqual((self.pending().id, self.tree()), (review_id, before))
        person.managed_imports = "pausing"
        opened.commit()
        self.assertEqual(self.call(*request)[0], 200)
        person.managed_imports = "on"
        opened.commit()
        before = self.tree()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"), (409, {"error": managed_switch.REFUSED}))
        self.assertEqual(self.tree(), before)

    def test_keep_both_places_the_held_copy_in_google_only_and_never_confirms(self):
        before, hold = self.confirmed(), self.hold()
        review_id = self.pending().id
        status, body = self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["review"]["status"], "kept_both")
        self.assertEqual((body["review"]["kept_in_immich"], body["review"]["undo_until"]), (False, body["review"]["resolved_at"] + review.UNDO_WINDOW))
        placed = self.world.root / "jo" / "google-only" / "2019" / "08" / PAIR_NAME
        self.assertEqual(sha1_of(placed), sha1_of(hold))
        self.assertTrue(hold.is_file())
        kept = self.item_named(PAIR_NAME)
        self.assertEqual((kept.person_id, kept.path, kept.export_id, kept.confirmed_in_google), (self.world.ids["jo"], f"jo/google-only/2019/08/{PAIR_NAME}", self.export.id, False))
        self.assertEqual(body["review"]["kept_item_id"], kept.id)
        self.assertEqual({key: flag for key, flag in self.confirmed().items() if key in before}, before)
        self.assertEqual(self.decision_of(PAIR_NAME).tier, 4)
        self.assertEqual(self.world.scanned()[-1], "lib-jo")

    def test_skip_is_not_a_server_action_and_changes_nothing(self):
        before_tree, before_flags = self.tree(), self.confirmed()
        review_id = self.pending().id
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "skip"}),
                         (400, {"error": "action is keep_both; skip leaves the pair for later and saves nothing"}))
        with self.assertRaises(review.WrongState):
            review.resolve(self.opened, self.world.photos, review_id, "skip", 1.0, review.FileEffects())
        self.assertEqual((self.tree(), self.confirmed()), (before_tree, before_flags))
        row = self.opened.get(ReviewItem, review_id)
        self.assertEqual((row.status, row.resolved_at), ("pending", None))
        self.assertIsNotNone(row.hold_path)

    def test_a_decided_pair_cannot_be_decided_again(self):
        review_id = self.pending().id
        self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
        before_tree, before_flags = self.tree(), self.confirmed()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                         (409, {"error": "this pair is already decided; undo that decision first"}))
        self.assertEqual((self.tree(), self.confirmed()), (before_tree, before_flags))

    def test_a_pair_whose_decision_was_reversed_cannot_be_decided(self):
        row = self.pending()
        opened = self.opened
        opened.get(DedupeDecision, row.decision_id).reversed_at = 5.0
        opened.commit()
        before = self.tree()
        self.assertEqual(self.call("POST", f"/api/review/{row.id}/resolve", {"action": "keep_both"}),
                         (409, {"error": "this pair's dedupe decision was reversed"}))
        self.assertEqual(self.tree(), before)

    def test_keep_both_without_the_held_copy_is_refused(self):
        self.hold().unlink()
        before = self.tree()
        self.assertEqual(self.call("POST", f"/api/review/{self.pending().id}/resolve", {"action": "keep_both"}),
                         (409, {"error": "the held copy from the export is gone, so it cannot be kept"}))
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.pending().status, "pending")

    def test_keep_both_refuses_a_hold_that_no_longer_matches_the_staged_file(self):
        self.hold().write_bytes(b"something else entirely")
        self.assertEqual(self.call("POST", f"/api/review/{self.pending().id}/resolve", {"action": "keep_both"}),
                         (409, {"error": "the held copy no longer matches the file in the export, so it was not kept"}))
        self.assertFalse((self.world.root / "jo" / "google-only" / "2019" / "08" / PAIR_NAME).exists())

    def test_keep_both_that_fails_after_copying_leaves_nothing_behind(self):
        before_tree, before_flags = self.tree(), self.confirmed()
        review_id = self.pending().id
        for failure in (exiftool.WriteFailed("bad tag"), exiftool.Missing("no exiftool"), PermissionError("read-only")):
            with self.subTest(failure=failure), mock.patch.object(place.xmp, "fill", side_effect=failure):
                self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                                 (409, {"error": "the held copy could not be placed in google-only; nothing was changed"}))
                self.assertEqual(self.tree(), before_tree)
                self.assertEqual(self.confirmed(), before_flags)
                self.assertEqual(self.pending().id, review_id)
        with mock.patch.object(place.xmp, "fill", side_effect=RuntimeError("unexpected")), self.assertRaises(RuntimeError):
            with review.saving(self.opened) as effects:
                review.resolve(self.opened, self.world.photos, review_id, "keep_both", 1.0, effects)
        self.assertEqual(self.tree(), before_tree)

    def test_keep_both_rollback_skips_a_file_it_did_not_place_and_still_answers_409(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        stray = folder / "AAA_arrived_meanwhile.JPG"
        before_flags, review_id = self.confirmed(), self.pending().id

        def fill_and_race(*args, **kwargs):
            stray.write_bytes(b"a file someone else put here")
            raise exiftool.WriteFailed("bad tag")

        with mock.patch.object(place.xmp, "fill", side_effect=fill_and_race), mock.patch.object(review.monitoring, "log") as logged:
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                             (409, {"error": "the held copy could not be placed in google-only; nothing was changed"}))
        self.assertEqual(stray.read_bytes(), b"a file someone else put here")
        self.assertFalse((folder / PAIR_NAME).exists())
        self.assertEqual(self.confirmed(), before_flags)
        self.assertEqual(self.pending().id, review_id)
        self.assertEqual([c for c in logged.call_args_list if c.args[0].startswith("keep both")], [])

    def test_keep_both_rollback_that_cannot_remove_its_copy_still_answers_409(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        review_id = self.pending().id
        with mock.patch.object(place.xmp, "fill", side_effect=exiftool.WriteFailed("bad tag")), \
                mock.patch.object(review.paths, "drop_library_copy", side_effect=PermissionError("read-only")), \
                mock.patch.object(review.monitoring, "log") as logged:
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                             (409, {"error": "the change failed, and 1 file it made could not be removed"}))
        self.assertTrue((folder / PAIR_NAME).is_file())
        self.assertEqual(self.pending().id, review_id)
        self.assertEqual([c for c in logged.call_args_list if c.args[0].startswith("file changes")], [mock.call("file changes not undone", left=1)])

    def test_keep_both_rollback_leaves_an_identical_file_someone_else_added(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        other = folder / "AAA_identical_meanwhile.JPG"
        review_id, hold = self.pending().id, self.hold()

        def fill_and_race(*args, **kwargs):
            other.write_bytes(hold.read_bytes())
            raise exiftool.WriteFailed("bad tag")

        with mock.patch.object(place.xmp, "fill", side_effect=fill_and_race):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                             (409, {"error": "the held copy could not be placed in google-only; nothing was changed"}))
        self.assertEqual(other.read_bytes(), hold.read_bytes())
        self.assertFalse((folder / PAIR_NAME).exists())
        self.assertEqual(self.pending().id, review_id)

    def test_keep_both_whose_commit_fails_leaves_no_files(self):
        before_tree, before_flags = self.tree(), self.confirmed()
        review_id = self.pending().id
        with failing_commit(self.world.opened):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}), (409, {"error": "the change could not be saved, so it was undone"}))
        self.assertEqual((self.tree(), self.confirmed()), (before_tree, before_flags))
        self.assertEqual(self.pending().id, review_id)

    def cleaned(self):
        staging = self.world.root / "_inbox" / "jo" / "export-1" / "staging"
        hit = review.found(self.opened, self.pending().id)
        staged, found_sidecar = review.staged_sidecar(self.world.opened, self.world.photos, hit.export, hit.decision.source_path)
        self.assertIsNotNone(staged)
        raw = found_sidecar.read_text(encoding="utf-8")
        cleanup.clean(self.world.opened, self.world.photos, NOW + 15 * DAY, self.world.settings)
        self.world.opened.commit()
        self.assertFalse(staging.exists())
        return raw

    def test_keep_both_works_once_staging_is_cleaned(self):
        raw = self.cleaned()
        status, body = self.call("POST", f"/api/review/{self.pending().id}/resolve", {"action": "keep_both"})
        self.assertEqual(status, 200, body)
        self.assertTrue((self.world.root / "jo" / "google-only" / "2019" / "08" / PAIR_NAME).is_file())
        self.assertEqual(self.opened.get(MediaItem, body["review"]["kept_item_id"]).sidecar_json, raw)

    def staged_sidecar_of_the_pair(self):
        hit = review.found(self.opened, self.pending().id)
        _, found_sidecar = review.staged_sidecar(self.world.opened, self.world.photos, hit.export, hit.decision.source_path)
        self.assertIsNotNone(found_sidecar)
        return found_sidecar

    def kept_with_the_staged_sidecar_rewritten(self, rewrite, stored=lambda raw: None):
        found_sidecar = self.staged_sidecar_of_the_pair()
        raw = found_sidecar.read_text(encoding="utf-8")
        found_sidecar.write_bytes(rewrite(raw))
        pending = self.pending()
        pending.sidecar_json = stored(raw)
        self.world.opened.commit()
        status, body = self.call("POST", f"/api/review/{pending.id}/resolve", {"action": "keep_both"})
        self.assertEqual(status, 200, body)
        return raw, self.opened.get(MediaItem, body["review"]["kept_item_id"])

    def held_copy(self, raw):
        return raw.replace('"description": ""', '"description": "HELD-COPY made-up"')

    def test_keep_both_with_staging_reads_a_utf16_sidecar_when_the_hold_saved_none(self):
        raw, kept = self.kept_with_the_staged_sidecar_rewritten(lambda raw: raw.encode("utf-16"))
        self.assertEqual(kept.sidecar_json, raw)

    def test_keep_both_with_staging_reads_a_sidecar_with_a_byte_order_mark_when_the_hold_saved_none(self):
        raw, kept = self.kept_with_the_staged_sidecar_rewritten(lambda raw: b"\xef\xbb\xbf" + raw.encode())
        self.assertEqual(kept.sidecar_json, raw)

    def test_keep_both_prefers_a_staged_sidecar_that_parses_over_the_copy_saved_on_the_hold(self):
        raw, kept = self.kept_with_the_staged_sidecar_rewritten(lambda raw: raw.encode("utf-16"), self.held_copy)
        self.assertNotEqual(self.held_copy(raw), raw)
        self.assertEqual(kept.sidecar_json, raw)

    def test_keep_both_with_staging_falls_back_to_the_held_metadata_when_the_staged_sidecar_cannot_be_parsed(self):
        raw, kept = self.kept_with_the_staged_sidecar_rewritten(lambda raw: raw.encode()[:20], self.held_copy)
        self.assertEqual(kept.sidecar_json, self.held_copy(raw))

    def test_keep_both_with_staging_falls_back_to_the_held_metadata_when_the_staged_sidecar_is_over_the_limit(self):
        raw, kept = self.kept_with_the_staged_sidecar_rewritten(lambda raw: raw.encode() + b" " * review.sidecar.LIMIT, self.held_copy)
        self.assertEqual(kept.sidecar_json, self.held_copy(raw))

    def held_video_kept_after_cleanup(self, from_still):
        self.cleaned()
        pending = self.pending()
        old = self.hold()
        video = old.with_name("IMG_1005.MP4")
        fixtures.make_video(video)
        old.unlink()
        pending.hold_path = str(video.relative_to(self.world.root))
        pending.hold_sha1 = sha1_of(video)
        pending.sidecar_from_still = from_still
        pending.sidecar_json = '{"photoTakenTime": {"timestamp": "1562243415"}, "geoData": {"latitude": 40.7, "longitude": -74.0}, "description": "d"}'
        self.world.opened.commit()
        with mock.patch.object(review, "read_tags", return_value={"Keys:CreationDate": "2019:07:04 08:30:15"}):
            status, body = self.call("POST", f"/api/review/{pending.id}/resolve", {"action": "keep_both"})
        self.assertEqual(status, 200, body)
        return self.opened.get(MediaItem, body["review"]["kept_item_id"])

    def test_a_held_video_with_its_stills_sidecar_keeps_its_local_only_date_when_kept_after_cleanup(self):
        kept = self.held_video_kept_after_cleanup(True)
        self.assertEqual((kept.captured_local, kept.captured_utc, kept.time_source), ("2019-07-04T08:30:15", None, "unknown"))
        self.assertEqual((kept.lat, kept.lon, kept.gps_source), (40.7, -74.0, "google"))

    def test_a_held_video_with_a_sidecar_of_its_own_takes_the_sidecar_instant_when_kept_after_cleanup(self):
        kept = self.held_video_kept_after_cleanup(False)
        self.assertEqual((kept.captured_local, kept.captured_utc, kept.time_source), ("2019-07-04T08:30:15", 1562243415.0, "sidecar_offset"))

    def test_keep_both_records_a_borrowed_sidecar_on_the_kept_row_and_not_a_sidecar_of_its_own(self):
        self.assertTrue(self.held_video_kept_after_cleanup(True).sidecar_from_still)

    def test_keep_both_records_no_borrowing_for_a_sidecar_of_its_own(self):
        self.assertFalse(self.held_video_kept_after_cleanup(False).sidecar_from_still)

    def held_video_kept_with_staging(self, own_sidecar):
        staging = self.world.root / "_inbox" / "jo" / "export-1" / "staging"
        pending = self.pending()
        old = self.hold()
        hit = review.found(self.opened, pending.id)
        staged_still, still_sidecar = review.staged_sidecar(self.world.opened, self.world.photos, hit.export, hit.decision.source_path)
        stills_data = json.loads(still_sidecar.read_text(encoding="utf-8"))
        stills_data["photoTakenTime"]["timestamp"] = "1562243415"
        still_sidecar.write_text(json.dumps(stills_data), encoding="utf-8")
        staged_video = staged_still.with_name("IMG_1005.MP4")
        fixtures.make_video(staged_video)
        if own_sidecar:
            staged_video.with_name("IMG_1005.MP4.json").write_text(
                '{"photoTakenTime": {"timestamp": "1562243415"}, "geoData": {"latitude": 1.5, "longitude": 2.5}, "description": "own"}', encoding="utf-8")
        hit.decision.source_path = str(staged_video.relative_to(staging))
        video = old.with_name("IMG_1005.MP4")
        video.write_bytes(staged_video.read_bytes())
        old.unlink()
        pending.hold_path = str(video.relative_to(self.world.root))
        pending.hold_sha1 = sha1_of(video)
        self.world.opened.commit()
        with mock.patch.object(review, "read_tags", return_value={"Keys:CreationDate": "2019:07:04 08:30:15"}):
            status, body = self.call("POST", f"/api/review/{pending.id}/resolve", {"action": "keep_both"})
        self.assertEqual(status, 200, body)
        return self.opened.get(MediaItem, body["review"]["kept_item_id"])

    def test_a_held_video_whose_stills_only_sidecar_is_beside_the_album_copy_keeps_its_local_only_date_with_staging_present(self):
        staging = self.world.root / "_inbox" / "jo" / "export-1" / "staging"
        pending = self.pending()
        old = self.hold()
        hit = review.found(self.opened, pending.id)
        staged_still, still_sidecar = review.staged_sidecar(self.world.opened, self.world.photos, hit.export, hit.decision.source_path)
        borrowed = json.loads(still_sidecar.read_text(encoding="utf-8"))
        borrowed["photoTakenTime"]["timestamp"] = "1562243415"
        album = staged_still.parent.parent / "Family"
        album.mkdir()
        (album / staged_still.name).write_bytes(staged_still.read_bytes())
        (album / still_sidecar.name).write_text(json.dumps(borrowed), encoding="utf-8")
        still_sidecar.unlink()
        staged_video = staged_still.with_name("IMG_1005.MP4")
        fixtures.make_video(staged_video)
        hit.decision.source_path = str(staged_video.relative_to(staging))
        video = old.with_name("IMG_1005.MP4")
        video.write_bytes(staged_video.read_bytes())
        old.unlink()
        pending.hold_path = str(video.relative_to(self.world.root))
        pending.hold_sha1 = sha1_of(video)
        pending.sidecar_from_still = True
        pending.sidecar_json = json.dumps(borrowed)
        self.world.opened.commit()
        with mock.patch.object(review, "read_tags", return_value={"Keys:CreationDate": "2019:07:04 08:30:15"}):
            status, body = self.call("POST", f"/api/review/{pending.id}/resolve", {"action": "keep_both"})
        self.assertEqual(status, 200, body)
        kept = self.opened.get(MediaItem, body["review"]["kept_item_id"])
        self.assertEqual((kept.captured_local, kept.captured_utc, kept.time_source), ("2019-07-04T08:30:15", None, "unknown"))

    def test_a_held_video_without_a_sidecar_of_its_own_keeps_its_local_only_date_when_kept_with_staging_present(self):
        kept = self.held_video_kept_with_staging(False)
        self.assertEqual((kept.captured_local, kept.captured_utc, kept.time_source), ("2019-07-04T08:30:15", None, "unknown"))
        self.assertIn(PAIR_NAME, kept.sidecar_json)

    def test_a_held_video_with_a_sidecar_of_its_own_takes_the_sidecar_instant_when_kept_with_staging_present(self):
        kept = self.held_video_kept_with_staging(True)
        self.assertEqual((kept.captured_local, kept.captured_utc, kept.time_source), ("2019-07-04T08:30:15", 1562243415.0, "sidecar_offset"))
        self.assertEqual((kept.lat, kept.lon), (1.5, 2.5))

    def test_keep_both_after_cleanup_refuses_a_hold_that_changed_since_it_was_verified(self):
        self.cleaned()
        before_flags, review_id = self.confirmed(), self.pending().id
        self.hold().write_bytes(b"changed after it was verified")
        before = self.tree()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                         (409, {"error": "the held copy no longer matches the file in the export, so it was not kept"}))
        self.assertEqual((self.tree(), self.confirmed()), (before, before_flags))
        self.assertEqual(self.pending().id, review_id)

    def test_a_pair_kept_before_cleanup_and_undone_after_it_can_be_kept_again(self):
        review_id = self.pending().id
        staging = self.world.root / "_inbox" / "jo" / "export-1" / "staging"
        with mock.patch.object(review_api, "now", return_value=NOW + 5 * DAY):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})[0], 200)
        cleanup.clean(self.world.opened, self.world.photos, NOW + 15 * DAY, self.world.settings)
        self.world.opened.commit()
        self.assertFalse(staging.exists())
        with mock.patch.object(review_api, "now", return_value=NOW + 16 * DAY):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
            status, body = self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["review"]["status"], "kept_both")
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
            self.hold().write_bytes(b"changed after it was held")
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                             (409, {"error": "the held copy no longer matches the file in the export, so it was not kept"}))

    def test_keep_both_refuses_a_hold_nothing_can_check_any_more(self):
        staging = self.world.root / "_inbox" / "jo" / "export-1" / "staging"
        for path in sorted(staging.rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        opened = self.opened
        opened.get(ReviewItem, self.pending().id).hold_sha1 = None
        opened.commit()
        before, review_id = self.tree(), self.pending().id
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                         (409, {"error": "the held copy can no longer be checked against the export, so it was not kept"}))
        self.assertEqual(self.tree(), before)

    def test_a_bad_action_is_400(self):
        review_id = self.pending().id
        for body, message in (({"action": "delete"}, "action is keep_both; skip leaves the pair for later and saves nothing"), ({}, "action is required"), ({"action": 3}, "action must be text")):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", body), (400, {"error": message}))
        with self.assertRaises(review.WrongState):
            review.resolve(self.opened, self.world.photos, review_id, "delete", 1.0, review.FileEffects())


class UndoTests(ReviewCase):
    def resolve(self, action):
        review_id = self.pending().id
        status, body = self.call("POST", f"/api/review/{review_id}/resolve", {"action": action})
        self.assertEqual(status, 200, body)
        return review_id, body["review"]["resolved_at"]

    def test_past_decisions_list_every_pair_still_inside_its_undo_window(self):
        review_id, _ = self.resolve("keep_both")
        with mock.patch.object(review, "LIST_LIMIT", 0):
            status, body = self.call("GET", "/api/review?status=kept_both")
        self.assertEqual((status, [listed["id"] for listed in body["reviews"]]), (200, [review_id]))
        opened = self.opened
        opened.get(ReviewItem, review_id).resolved_at = 1.0
        opened.commit()
        with mock.patch.object(review, "LIST_LIMIT", 0):
            self.assertEqual(self.call("GET", "/api/review?status=kept_both")[1]["reviews"], [])

    def test_undoing_keep_both_takes_the_copy_back_out_and_returns_the_pair(self):
        before_tree, before_flags = self.tree(), self.confirmed()
        review_id, _ = self.resolve("keep_both")
        status, body = self.call("POST", f"/api/review/{review_id}/undo")
        self.assertEqual(status, 200, body)
        self.assertEqual((body["review"]["status"], body["review"]["resolved_at"], body["review"]["kept_item_id"]), ("pending", None, None))
        self.assertEqual(self.tree(), before_tree)
        self.assertEqual(self.confirmed(), before_flags)
        self.assertEqual(self.opened.execute(select(MediaItem).where(MediaItem.path.like(f"%{PAIR_NAME}"), MediaItem.source == "takeout")).all(), [])
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})[0], 200)

    def already_there(self, sidecar):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        folder.mkdir(parents=True, exist_ok=True)
        photo = folder / PAIR_NAME
        photo.write_bytes(self.hold().read_bytes())
        if sidecar is not None:
            photo.with_name(f"{PAIR_NAME}.xmp").write_bytes(sidecar)
        return photo, photo.with_name(f"{PAIR_NAME}.xmp")

    def test_undo_leaves_an_identical_photo_and_sidecar_that_were_already_there(self):
        for sidecar_data in (b"<x:xmpmeta>edited by you</x:xmpmeta>", None):
            with self.subTest(had_sidecar=sidecar_data is not None):
                photo, sidecar = self.already_there(sidecar_data)
                data = photo.read_bytes()
                review_id, _ = self.resolve("keep_both")
                kept_sidecar = sidecar.read_bytes() if sidecar.exists() else None
                self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
                self.assertEqual(photo.read_bytes(), data)
                if sidecar_data is None:
                    self.assertFalse(sidecar.exists())
                else:
                    self.assertEqual(sidecar.read_bytes(), kept_sidecar)
                self.assertEqual(self.opened.execute(select(MediaItem).where(MediaItem.path.like(f"%{PAIR_NAME}"), MediaItem.source == "takeout")).all(), [])
                self.assertEqual([path.name for path in self.world.root.rglob(".dropping-*")], [])
                photo.unlink()
                sidecar.unlink(missing_ok=True)

    def test_undo_leaves_a_sidecar_that_was_already_there_and_takes_the_photo_it_copied(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        folder.mkdir(parents=True, exist_ok=True)
        sidecar = folder / f"{PAIR_NAME}.xmp"
        sidecar.write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        review_id, _ = self.resolve("keep_both")
        self.assertTrue((folder / PAIR_NAME).is_file())
        kept_sidecar = sidecar.read_bytes()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertFalse((folder / PAIR_NAME).exists())
        self.assertEqual(sidecar.read_bytes(), kept_sidecar)

    def test_undo_leaves_a_row_and_file_that_were_already_recorded(self):
        photo, _ = self.already_there(None)
        opened = self.opened
        opened.add(MediaItem(person_id=self.world.ids["jo"], source="takeout", path=str(photo.relative_to(self.world.root)),
                             sha1=sha1_of(photo), bytes=photo.stat().st_size, indexed_at=1.0))
        opened.commit()
        before = self.tree()
        review_id, _ = self.resolve("keep_both")
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(self.tree(), before)
        self.assertEqual(len(self.opened.execute(select(MediaItem).where(MediaItem.path == str(photo.relative_to(self.world.root)))).all()), 1)

    def test_undo_follows_the_latest_keep_both_even_when_the_clock_went_back(self):
        photo, sidecar = self.already_there(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        with mock.patch.object(review_api, "now", return_value=NOW + 2 * DAY):
            review_id, _ = self.resolve("keep_both")
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        photo.unlink()
        sidecar.unlink()
        before = self.tree()
        with mock.patch.object(review_api, "now", return_value=NOW + DAY):
            self.resolve("keep_both")
            self.assertTrue(photo.is_file())
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(self.tree(), before)

    def kept_then_reassigned(self, photo_at_target=True, sidecar_at_target=False):
        review_id, _ = self.resolve("keep_both")
        kept_id = self.item_named(PAIR_NAME).id
        mine = self.world.root / "jo" / "google-only" / "2019" / "08" / PAIR_NAME
        target = self.world.root / "sam" / "google-only" / "2019" / "08" / PAIR_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        mine.with_name(f"{PAIR_NAME}.xmp").write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        if photo_at_target:
            target.write_bytes(mine.read_bytes())
        if sidecar_at_target:
            target.with_name(f"{PAIR_NAME}.xmp").write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        before = self.tree()
        status, body = self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["sam"]})
        self.assertEqual(status, 200, body)
        return review_id, kept_id, mine, target, before

    def test_undo_after_a_reassign_over_an_identical_photo_and_sidecar_leaves_both_byte_for_byte(self):
        review_id, _, mine, target, before = self.kept_then_reassigned(sidecar_at_target=True)
        sam = {key: value for key, value in before.items() if key.startswith("sam/")}
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual({key: value for key, value in self.tree().items() if key.startswith("sam/")}, sam)
        self.assertEqual(target.with_name(f"{PAIR_NAME}.xmp").read_bytes(), b"<x:xmpmeta>edited by you</x:xmpmeta>")
        self.assertFalse(mine.exists())
        self.assertEqual(self.pending().id, review_id)
        self.assertEqual([path.name for path in self.world.root.rglob(".dropping-*")], [])

    def test_undo_after_a_reassign_over_an_identical_photo_takes_only_the_sidecar_the_reassign_made(self):
        review_id, _, _, target, before = self.kept_then_reassigned()
        self.assertTrue(target.with_name(f"{PAIR_NAME}.xmp").is_file())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(sha1_of(target), before[str(target.relative_to(self.world.root))])
        self.assertFalse(target.with_name(f"{PAIR_NAME}.xmp").exists())

    def test_undo_after_a_reassign_over_nothing_removes_what_the_reassign_made(self):
        review_id, _, mine, target, _ = self.kept_then_reassigned(photo_at_target=False)
        self.assertTrue(target.is_file())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertFalse(target.exists())
        self.assertFalse(target.with_name(f"{PAIR_NAME}.xmp").exists())
        self.assertFalse(mine.exists())
        self.assertEqual(self.pending().id, review_id)

    def test_undo_after_two_reassigns_follows_the_last_one(self):
        review_id, kept_id, mine, target, _ = self.kept_then_reassigned(photo_at_target=False)
        mine.write_bytes(target.read_bytes())
        mine.with_name(f"{PAIR_NAME}.xmp").write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        jo = {key: value for key, value in self.tree().items() if key.startswith("jo/")}
        status, body = self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["jo"]})
        self.assertEqual(status, 200, body)
        self.assertFalse(target.exists())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual({key: value for key, value in self.tree().items() if key.startswith("jo/")}, jo)
        self.assertFalse(target.with_name(f"{PAIR_NAME}.xmp").exists())

    def test_undo_after_two_reassigns_over_nothing_removes_the_copy(self):
        before = self.tree()
        review_id, kept_id, mine, _, _ = self.kept_then_reassigned(photo_at_target=False)
        status, body = self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["jo"]})
        self.assertEqual(status, 200, body)
        self.assertTrue(mine.is_file())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(self.tree(), before)

    def adopted_then_reassigned(self, photo_at_target):
        photo, _ = self.already_there(None)
        data = photo.read_bytes()
        review_id, _ = self.resolve("keep_both")
        kept_id = self.item_named(PAIR_NAME).id
        target = self.world.root / "sam" / "google-only" / "2019" / "08" / PAIR_NAME
        if photo_at_target:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        status, body = self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["sam"]})
        self.assertEqual(status, 200, body)
        return review_id, kept_id, photo, target, data

    def test_undo_after_keep_both_adopted_a_photo_and_a_reassign_moved_it_keeps_the_photo(self):
        review_id, _, photo, target, data = self.adopted_then_reassigned(True)
        self.assertFalse(photo.exists())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(target.read_bytes(), data)
        self.assertFalse(target.with_name(f"{PAIR_NAME}.xmp").exists())
        self.assertFalse(photo.exists())
        self.assertEqual(self.pending().id, review_id)
        self.assertEqual([path.name for path in self.world.root.rglob(".dropping-*")], [])

    def test_undo_after_an_adopted_photo_was_reassigned_twice_keeps_it_where_it_ended(self):
        review_id, kept_id, photo, target, data = self.adopted_then_reassigned(False)
        status, body = self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["jo"]})
        self.assertEqual(status, 200, body)
        self.assertFalse(target.exists())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(photo.read_bytes(), data)
        self.assertFalse(target.exists())

    def test_undo_after_keep_both_adopted_a_row_and_a_reassign_moved_it_keeps_the_row_with_its_photo(self):
        photo, _ = self.already_there(None)
        opened = self.opened
        opened.add(MediaItem(person_id=self.world.ids["jo"], source="takeout", path=str(photo.relative_to(self.world.root)),
                             sha1=sha1_of(photo), bytes=photo.stat().st_size, indexed_at=1.0, export_id=self.export.id))
        opened.commit()
        data = photo.read_bytes()
        review_id, _ = self.resolve("keep_both")
        kept_id = self.item_named(PAIR_NAME).id
        self.assertEqual(self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["sam"]})[0], 200)
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        row = self.opened.get(MediaItem, kept_id)
        self.assertEqual((self.world.root / row.path).read_bytes(), data)

    def test_undo_after_an_adopted_sidecar_was_deleted_and_a_reassign_wrote_a_new_one_removes_it(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        folder.mkdir(parents=True, exist_ok=True)
        sidecar = folder / f"{PAIR_NAME}.xmp"
        sidecar.write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        review_id, _ = self.resolve("keep_both")
        kept_id = self.item_named(PAIR_NAME).id
        sidecar.unlink()
        sam = {key: value for key, value in self.tree().items() if key.startswith("sam/")}

        def fill(path, *args, **kwargs):
            paths.sidecar_of(path).write_bytes(b"<x:xmpmeta>from the Takeout metadata</x:xmpmeta>")
            return True

        with mock.patch.object(review.xmp, "fill", side_effect=fill):
            self.assertEqual(self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["sam"]})[0], 200)
        target = self.world.root / self.opened.get(MediaItem, kept_id).path
        self.assertEqual(target.with_name(f"{PAIR_NAME}.xmp").read_bytes(), b"<x:xmpmeta>from the Takeout metadata</x:xmpmeta>")
        (detail,) = self.opened.execute(select(Event.detail).where(Event.type == "media_reassigned", Event.subject == f"item {kept_id}")).scalars()
        self.assertEqual(review.adopted_in(detail), set())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertFalse(target.exists())
        self.assertFalse(target.with_name(f"{PAIR_NAME}.xmp").exists())
        self.assertEqual({key: value for key, value in self.tree().items() if key.startswith("sam/")}, sam)
        self.assertEqual(self.pending().id, review_id)

    def test_a_reassign_still_carries_an_adopted_sidecar_as_adopted(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{PAIR_NAME}.xmp").write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        review_id, _ = self.resolve("keep_both")
        kept_id = self.item_named(PAIR_NAME).id
        carried = (folder / f"{PAIR_NAME}.xmp").read_bytes()
        self.assertEqual(self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["sam"]})[0], 200)
        target = self.world.root / self.opened.get(MediaItem, kept_id).path
        (detail,) = self.opened.execute(select(Event.detail).where(Event.type == "media_reassigned", Event.subject == f"item {kept_id}")).scalars()
        self.assertEqual(review.adopted_in(detail), {"sidecar"})
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertFalse(target.exists())
        self.assertEqual(target.with_name(f"{PAIR_NAME}.xmp").read_bytes(), carried)

    def test_the_reassign_event_records_what_it_adopted_and_still_names_who_moved_it(self):
        _, kept_id, _, _, _ = self.kept_then_reassigned(sidecar_at_target=True)
        (detail,) = self.opened.execute(select(Event.detail).where(Event.type == "media_reassigned", Event.subject == f"item {kept_id}")).scalars()
        self.assertIn(f"{review.ADOPTED}photo, sidecar", detail)
        self.assertEqual(review.adopted_in(detail), {"photo", "sidecar"})
        self.assertEqual(review.adopted_in(f"{detail}, by person 7"), {"photo", "sidecar"})
        self.assertEqual(review.actor_of(f"{detail}, by person 7"), 7)

    def test_undo_after_keep_both_over_a_stale_row_restores_the_stale_state(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        relative = str((folder / PAIR_NAME).relative_to(self.world.root))
        opened = self.opened
        opened.add(MediaItem(person_id=self.world.ids["jo"], source="takeout", path=relative, sha1=sha1_of(self.hold()), bytes=1, indexed_at=1.0))
        opened.commit()
        before_tree = self.tree()
        review_id, _ = self.resolve("keep_both")
        self.assertTrue((folder / PAIR_NAME).is_file())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(self.tree(), before_tree)
        (row,) = self.opened.execute(select(MediaItem).where(MediaItem.path == relative)).scalars()
        self.assertEqual((row.sha1, row.bytes), (sha1_of(self.hold()), 1))
        self.assertEqual(self.opened.get(ReviewItem, review_id).status, "pending")

    def test_undo_after_keep_both_over_a_stale_row_and_a_reassign_to_an_empty_place_keeps_the_photo_the_row_points_at(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        relative = str((folder / PAIR_NAME).relative_to(self.world.root))
        opened = self.opened
        stale = MediaItem(person_id=self.world.ids["jo"], source="takeout", path=relative, sha1=sha1_of(self.hold()), bytes=1, indexed_at=1.0,
                          export_id=self.export.id)
        opened.add(stale)
        opened.commit()
        data = self.hold().read_bytes()
        review_id, _ = self.resolve("keep_both")
        self.assertEqual(self.call("POST", f"/api/media/{stale.id}/reassign", {"person_id": self.world.ids["sam"]})[0], 200)
        target = self.world.root / self.opened.get(MediaItem, stale.id).path
        self.assertTrue(target.is_relative_to(self.world.root / "sam" / "google-only"))
        self.assertFalse((folder / PAIR_NAME).exists())
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        row = self.opened.get(MediaItem, stale.id)
        self.assertEqual((row.person_id, row.path), (self.world.ids["sam"], str(target.relative_to(self.world.root))))
        self.assertEqual(target.read_bytes(), data)
        self.assertFalse(target.with_name(f"{PAIR_NAME}.xmp").exists())
        self.assertFalse((folder / PAIR_NAME).exists())
        self.assertEqual(self.opened.get(ReviewItem, review_id).status, "pending")
        self.assertEqual([path.name for path in self.world.root.rglob(".dropping-*")], [])

    def test_keep_both_over_a_stale_row_with_other_bytes_is_refused_and_changes_nothing(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        relative = str((folder / PAIR_NAME).relative_to(self.world.root))
        for file_there in (False, True):
            with self.subTest(file_there=file_there):
                opened = self.opened
                stale = MediaItem(person_id=self.world.ids["jo"], source="takeout", path=relative, sha1="0" * 40, bytes=1, indexed_at=1.0)
                opened.add(stale)
                opened.commit()
                if file_there:
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / PAIR_NAME).write_bytes(self.hold().read_bytes())
                before_tree, before_flags, review_id = self.tree(), self.confirmed(), self.pending().id
                self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                                 (409, {"error": "another photo is recorded at that place in google-only, so the pair was not kept"}))
                self.assertEqual((self.tree(), self.confirmed()), (before_tree, before_flags))
                row = self.opened.get(MediaItem, stale.id)
                self.assertEqual((row.sha1, row.bytes, row.path), ("0" * 40, 1, relative))
                decision = self.opened.get(DedupeDecision, self.pending().decision_id)
                self.assertIsNone(decision.takeout_item_id)
                self.assertEqual(self.opened.get(ReviewItem, review_id).status, "pending")
                opened = self.opened
                opened.delete(opened.get(MediaItem, stale.id))
                opened.commit()
                (folder / PAIR_NAME).unlink(missing_ok=True)

    def test_a_new_photo_beside_a_sidecar_that_cannot_be_read_is_taken_back(self):
        folder = self.world.root / "jo" / "google-only" / "2019" / "08"
        folder.mkdir(parents=True, exist_ok=True)
        sidecar = folder / f"{PAIR_NAME}.xmp"
        sidecar.write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        before_tree, review_id = self.tree(), self.pending().id
        real = type(sidecar).read_bytes

        def read_bytes(path):
            if path == sidecar:
                raise PermissionError("made unreadable")
            return real(path)

        with mock.patch.object(type(sidecar), "read_bytes", autospec=True, side_effect=read_bytes):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                             (409, {"error": "the held copy could not be placed in google-only; nothing was changed"}))
        self.assertFalse((folder / PAIR_NAME).exists())
        self.assertEqual(self.tree(), before_tree)
        self.assertEqual(self.pending().id, review_id)
        self.assertEqual(self.opened.execute(select(MediaItem).where(MediaItem.path.like(f"%{PAIR_NAME}"), MediaItem.source == "takeout")).all(), [])

    def test_a_keep_both_that_fails_puts_back_a_sidecar_it_changed(self):
        _, sidecar = self.already_there(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        before_tree, review_id = self.tree(), self.pending().id

        def fill(path, *args, **kwargs):
            sidecar.write_bytes(sidecar.read_bytes() + b"<x:merged/>")
            return True

        with mock.patch.object(place.xmp, "fill", side_effect=fill), failing_commit(self.world.opened):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"}),
                             (409, {"error": "the change could not be saved, so it was undone"}))
        self.assertEqual(sidecar.read_bytes(), b"<x:xmpmeta>edited by you</x:xmpmeta>")
        self.assertEqual(self.tree(), before_tree)
        self.assertEqual(self.pending().id, review_id)

    def test_an_undo_whose_commit_fails_keeps_the_copy_and_can_be_tried_again(self):
        review_id, _ = self.resolve("keep_both")
        kept_tree, kept_flags = self.tree(), self.confirmed()
        with failing_commit(self.world.opened):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"), (409, {"error": "the change could not be saved, so it was undone"}))
        self.assertEqual((self.tree(), self.confirmed()), (kept_tree, kept_flags))
        self.assertEqual(self.opened.get(ReviewItem, review_id).status, "kept_both")
        self.assertEqual([path.name for path in self.world.root.rglob(".dropping-*")], [])
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)

    def test_undo_is_allowed_inside_the_window_and_refused_after(self):
        review_id, resolved = self.resolve("keep_both")
        with mock.patch.object(review_api, "now", return_value=resolved + 14 * DAY):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"), (409, {"error": (
                "this decision is more than 14 days old and its held copy is cleaned up, so it can no longer be undone")}))
        self.assertEqual(self.pending_or_none(), None)
        with mock.patch.object(review_api, "now", return_value=resolved + 14 * DAY - 1):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(self.pending().id, review_id)

    def test_cleanup_removes_the_hold_only_after_the_window_so_undo_and_cleanup_never_overlap(self):
        review_id, resolved = self.resolve("keep_both")
        hold = self.world.root / self.opened.get(ReviewItem, review_id).hold_path
        cleanup.clean(self.world.reopen(), self.world.photos, resolved + 14 * DAY - 1, self.world.settings)
        self.world.opened.commit()
        self.assertTrue(hold.is_file())
        cleanup.clean(self.world.reopen(), self.world.photos, resolved + 14 * DAY, self.world.settings)
        self.world.opened.commit()
        self.assertFalse(hold.exists())
        with mock.patch.object(review_api, "now", return_value=resolved + 14 * DAY):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 409)

    def test_undo_without_the_hold_is_refused(self):
        review_id, _ = self.resolve("keep_both")
        (self.world.root / self.opened.get(ReviewItem, review_id).hold_path).unlink()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"),
                         (409, {"error": "the held copy from the export is gone, so this decision can no longer be undone"}))

    def test_a_pending_pair_cannot_be_undone(self):
        self.assertEqual(self.call("POST", f"/api/review/{self.pending().id}/undo"), (409, {"error": "only a kept pair can be undone"}))

    def test_an_undone_status_cannot_be_undone(self):
        row = self.pending()
        opened = self.opened
        found = opened.get(ReviewItem, row.id)
        found.status, found.resolved_at = "undone", 1.0
        opened.commit()
        self.assertEqual(self.call("POST", f"/api/review/{row.id}/undo")[0], 409)

    def test_undo_leaves_a_kept_copy_another_import_matched(self):
        review_id, _ = self.resolve("keep_both")
        opened = self.opened
        kept = self.item_named(PAIR_NAME)
        opened.add(DedupeDecision(export_id=self.export.id, account_id=self.world.account, source_path="later/IMG.JPG", person_id=kept.person_id,
                                  matched_item_id=kept.id, tier=1, reason="same SHA-1 as a takeout item", decided_by="auto", decided_at=2.0))
        opened.commit()
        before = self.tree()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"),
                         (409, {"error": "a later import matched the kept copy; reverse that decision before undoing this one"}))
        self.assertEqual(self.tree(), before)

    def test_a_reversed_pair_cannot_go_back_to_the_queue(self):
        review_id, _ = self.resolve("keep_both")
        self.assertEqual(self.call("POST", f"/api/decisions/{self.decision_of(PAIR_NAME).id}/reverse")[0], 200)
        before = self.tree()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"),
                         (409, {"error": "this pair's dedupe decision was reversed, so the pair can no longer go back to the queue"}))
        self.assertEqual(self.opened.get(ReviewItem, review_id).status, "kept_both")
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.call("GET", "/api/review?status=pending")[1]["reviews"], [])

    def test_undo_proceeds_once_the_later_match_is_reversed(self):
        review_id, _ = self.resolve("keep_both")
        opened = self.opened
        kept = self.item_named(PAIR_NAME)
        later = DedupeDecision(export_id=self.export.id, account_id=self.world.account, source_path="later/IMG.JPG", person_id=kept.person_id,
                               matched_item_id=kept.id, tier=1, reason="same SHA-1 as a takeout item", decided_by="auto", decided_at=2.0)
        opened.add(later)
        opened.commit()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 409)
        self.assertEqual(self.call("POST", f"/api/decisions/{later.id}/reverse")[0], 200)
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertFalse((self.world.root / "jo" / "google-only" / "2019" / "08" / PAIR_NAME).exists())

    def test_an_undo_that_dies_before_its_commit_gets_its_sidecar_put_back_by_cleanup(self):
        photo, sidecar = self.already_there(None)
        data = photo.read_bytes()
        review_id, resolved_at = self.resolve("keep_both")
        if not sidecar.exists():
            sidecar.write_bytes(b"<x:xmpmeta>written by keep both</x:xmpmeta>")
        xmp_data, before = sidecar.read_bytes(), self.tree()
        self.opened.close()
        dying = Session(self.world.engine)
        review.undo(dying, self.world.photos, review_id, resolved_at + 1, review.FileEffects())
        dying.close()
        self.assertFalse(sidecar.exists())
        (aside,) = photo.parent.glob(f"{paths.DROPPING}*{paths.SIDECAR_SUFFIX}")
        opened = self.opened
        report = cleanup.clean(opened, self.world.photos, aside.stat().st_ctime + cleanup.DROPPING_GRACE + 1, self.world.settings)
        opened.commit()
        self.assertEqual(report.restored, 1)
        self.assertEqual((photo.read_bytes(), sidecar.read_bytes()), (data, xmp_data))
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.opened.get(ReviewItem, review_id).status, "kept_both")
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(photo.read_bytes(), data)
        self.assertFalse(sidecar.exists())
        self.assertEqual([path.name for path in self.world.root.rglob(".dropping-*")], [])

    def test_an_undo_of_a_photo_whose_sidecar_name_is_as_long_as_a_set_aside_name_allows_goes_both_ways(self):
        photo, sidecar = self.already_there(None)
        review_id, resolved_at = self.resolve("keep_both")
        if not sidecar.exists():
            sidecar.write_bytes(b"<x:xmpmeta>written by keep both</x:xmpmeta>")
        longest = 255 - len(f"{paths.DROPPING}0123456789abcdef-")
        named = photo.with_name("L" * (longest - len(photo.suffix) - len(paths.SIDECAR_SUFFIX)) + photo.suffix)
        long_sidecar = paths.sidecar_of(named)
        self.assertEqual(len(long_sidecar.name), longest)
        os.rename(photo, named)
        os.rename(sidecar, long_sidecar)
        opened = self.opened
        row = opened.execute(select(MediaItem).where(MediaItem.path == str(photo.relative_to(self.world.root)))).scalar_one()
        row.path = str(named.relative_to(self.world.root))
        opened.commit()
        data, xmp_data, before = named.read_bytes(), long_sidecar.read_bytes(), self.tree()
        self.opened.close()
        dying = Session(self.world.engine)
        review.undo(dying, self.world.photos, review_id, resolved_at + 1, review.FileEffects())
        dying.close()
        (aside,) = named.parent.glob(f"{paths.DROPPING}*{paths.SIDECAR_SUFFIX}")
        self.assertEqual(len(aside.name), 255)
        opened = self.opened
        report = cleanup.clean(opened, self.world.photos, aside.stat().st_ctime + cleanup.DROPPING_GRACE + 1, self.world.settings)
        opened.commit()
        self.assertEqual(report.restored, 1)
        self.assertEqual((named.read_bytes(), long_sidecar.read_bytes()), (data, xmp_data))
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(photo.read_bytes(), data)
        self.assertFalse(named.exists())
        self.assertFalse(long_sidecar.exists())
        self.assertFalse(sidecar.exists())
        self.assertEqual([path.name for path in self.world.root.rglob(".dropping-*")], [])

    def test_a_sidecar_left_behind_by_an_undo_that_committed_is_never_put_back(self):
        photo, sidecar = self.already_there(None)
        relative = str(photo.relative_to(self.world.root))
        opened = self.opened
        opened.add(MediaItem(person_id=self.world.ids["jo"], source="takeout", path=relative, sha1=sha1_of(photo), bytes=photo.stat().st_size, indexed_at=1.0))
        opened.commit()
        for kept_again in (False, True):
            with self.subTest(kept_again=kept_again):
                review_id, _ = self.resolve("keep_both")
                if not sidecar.exists():
                    sidecar.write_bytes(b"<x:xmpmeta>written by keep both</x:xmpmeta>")
                with mock.patch.object(paths.SetAside, "finish"):
                    self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
                (aside,) = photo.parent.glob(f"{paths.DROPPING}*{paths.SIDECAR_SUFFIX}")
                self.assertFalse(sidecar.exists())
                if kept_again:
                    self.assertEqual(self.resolve("keep_both")[0], review_id)
                    sidecar.unlink(missing_ok=True)
                data, rows = photo.read_bytes(), self.opened.execute(select(MediaItem.id).where(MediaItem.path == relative)).scalars().all()
                opened = self.opened
                report = cleanup.clean(opened, self.world.photos, aside.stat().st_ctime + cleanup.DROPPING_GRACE + 1, self.world.settings)
                opened.commit()
                self.assertEqual((report.restored, report.dropped), (0, 1))
                self.assertFalse(aside.exists())
                self.assertFalse(paths.record_of(aside).exists())
                self.assertFalse(sidecar.exists())
                self.assertEqual(photo.read_bytes(), data)
                self.assertEqual(self.opened.execute(select(MediaItem.id).where(MediaItem.path == relative)).scalars().all(), rows)
                if kept_again:
                    self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)

    def test_a_failing_sidecar_removal_on_undo_changes_nothing(self):
        review_id, _ = self.resolve("keep_both")
        kept = self.item_named(PAIR_NAME)
        sidecar = (self.world.root / kept.path).with_name(f"{PAIR_NAME}.xmp")
        if not sidecar.exists():
            sidecar.write_bytes(b"<x:xmpmeta/>")
        before = self.tree()
        real = os.rename

        def rename(source, target):
            if str(source).endswith(".xmp"):
                raise PermissionError("made to fail")
            return real(source, target)

        with mock.patch.object(paths.os, "rename", side_effect=rename):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"),
                             (409, {"error": "the kept copy could not be removed, so nothing was changed"}))
        self.assertEqual(self.tree(), before)
        row = self.opened.get(ReviewItem, review_id)
        self.assertEqual(row.status, "kept_both")
        self.assertEqual(self.opened.get(DedupeDecision, row.decision_id).takeout_item_id, kept.id)
        self.assertIsNotNone(self.opened.get(MediaItem, kept.id))
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)

    def test_undo_detaches_a_kept_copy_that_another_decision_also_placed(self):
        review_id, _ = self.resolve("keep_both")
        opened = self.opened
        kept = self.item_named(PAIR_NAME)
        opened.add(DedupeDecision(export_id=self.export.id, account_id=self.world.account, source_path="other/IMG.JPG", person_id=kept.person_id,
                                  takeout_item_id=kept.id, tier=5, reason="no match", decided_by="auto", decided_at=2.0))
        opened.commit()
        before = self.tree()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(self.tree(), before)
        self.assertIsNotNone(self.opened.get(MediaItem, kept.id))

    def test_undo_leaves_a_kept_copy_that_moved_away_from_google_only(self):
        review_id, _ = self.resolve("keep_both")
        opened = self.opened
        opened.get(MediaItem, self.item_named(PAIR_NAME).id).path = "jo/originals/moved-away.JPG"
        opened.commit()
        before = self.tree()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"),
                         (409, {"error": "the kept copy is not where it was placed, so it was left alone"}))
        self.assertEqual(self.tree(), before)

    def pending_or_none(self):
        return self.opened.execute(select(ReviewItem).where(ReviewItem.status == "pending")).scalar_one_or_none()


class AdoptedPhotoMovesBackTests(ReviewCase):
    def adopted_then_reassigned(self, sidecar=None):
        found = self.world.root / "jo" / "google-only" / "2019" / "08" / PAIR_NAME
        found.parent.mkdir(parents=True, exist_ok=True)
        found.write_bytes(self.hold().read_bytes())
        if sidecar is not None:
            paths.sidecar_of(found).write_bytes(sidecar)
        before = self.tree()
        review_id = self.pending().id
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})[0], 200)
        kept, kept_id = self.tree(), self.item_named(PAIR_NAME).id
        status, body = self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["sam"]})
        self.assertEqual(status, 200, body)
        moved = self.world.root / self.opened.get(MediaItem, kept_id).path
        self.assertFalse(found.exists())
        return review_id, kept_id, found, moved, before if sidecar is None else kept

    def leftovers(self):
        return [path.name for path in self.world.root.rglob("*") if path.name.startswith((paths.DROPPING, paths.PLACING))]

    def details(self, kind):
        return [row.detail for row in self.opened.execute(select(Event).where(Event.type == kind).order_by(Event.id)).scalars()]

    def test_undo_after_keep_both_adopted_a_photo_and_a_reassign_moved_it_puts_it_back_where_keep_both_found_it(self):
        for sidecar in (None, b"<x:xmpmeta>edited by you</x:xmpmeta>"):
            with self.subTest(had_sidecar=sidecar is not None):
                review_id, kept_id, found, moved, expected = self.adopted_then_reassigned(sidecar)
                self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
                self.assertEqual(self.tree(), expected)
                self.assertFalse(moved.exists())
                self.assertIsNone(self.opened.get(MediaItem, kept_id))
                self.assertEqual(self.pending().id, review_id)
                self.assertEqual(self.leftovers(), [])
                self.assertRegex(self.details("review_resolved")[-1], r"; found at person \d+, place [0-9a-f]{16}$")
                self.assertIn(review.CARRIES_FOUND, self.details("media_reassigned")[-1])
                self.assertRegex(self.details("review_undone")[-1], rf"^{review.MOVED_BACK}, copy [0-9a-f]{{16}}$")
                self.assertEqual(review.adopted_in(self.details("review_resolved")[-1]), {"photo"} | ({"sidecar"} if sidecar else set()))
                for detail in self.details("review_resolved") + self.details("media_reassigned") + self.details("review_undone"):
                    self.assertNotIn(PAIR_NAME, detail or "")
                found.unlink()
                paths.sidecar_of(found).unlink(missing_ok=True)

    def test_undo_leaves_the_photo_where_it_is_when_something_else_is_now_where_keep_both_found_it(self):
        for taken in ("photo", "sidecar"):
            with self.subTest(taken=taken):
                review_id, _, found, moved, _ = self.adopted_then_reassigned()
                data = moved.read_bytes()
                there = found if taken == "photo" else paths.sidecar_of(found)
                there.write_bytes(b"something put there since")
                self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
                self.assertEqual(there.read_bytes(), b"something put there since")
                self.assertEqual(found.exists(), taken == "photo")
                self.assertEqual(moved.read_bytes(), data)
                self.assertEqual(self.leftovers(), [])
                self.assertEqual(self.pending().id, review_id)
                there.unlink()
                moved.unlink()

    def test_undo_keeps_todays_behaviour_for_a_keep_both_recorded_without_its_place(self):
        review_id, _, found, moved, _ = self.adopted_then_reassigned()
        opened = self.opened
        kept = opened.execute(select(Event).where(Event.type == "review_resolved")).scalar_one()
        kept.detail = kept.detail.split(review.FOUND_AT)[0]
        opened.commit()
        data = moved.read_bytes()
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(moved.read_bytes(), data)
        self.assertFalse(found.exists())
        self.assertNotIn(review.MOVED_BACK, self.details("review_undone")[-1] or "")

    def test_a_reassign_onto_a_sidecar_already_there_stops_the_photo_from_going_back(self):
        found = self.world.root / "jo" / "google-only" / "2019" / "08" / PAIR_NAME
        found.parent.mkdir(parents=True, exist_ok=True)
        found.write_bytes(self.hold().read_bytes())
        review_id = self.pending().id
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})[0], 200)
        kept_id = self.item_named(PAIR_NAME).id
        target = self.world.root / "sam" / "google-only" / "2019" / "08" / PAIR_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        if paths.sidecar_of(found).exists():
            paths.sidecar_of(target).write_bytes(paths.sidecar_of(found).read_bytes())
        else:
            paths.sidecar_of(found).write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
            paths.sidecar_of(target).write_bytes(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        self.assertEqual(self.call("POST", f"/api/media/{kept_id}/reassign", {"person_id": self.world.ids["sam"]})[0], 200)
        self.assertNotIn(review.CARRIES_FOUND, self.details("media_reassigned")[-1])
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertTrue(target.is_file())
        self.assertFalse(found.exists())

    def test_an_undo_whose_commit_fails_leaves_the_photo_where_the_reassign_put_it(self):
        review_id, _, _, _, expected = self.adopted_then_reassigned()
        before = self.tree()
        with failing_commit(self.world.opened):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo"), (409, {"error": "the change could not be saved, so it was undone"}))
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.opened.get(ReviewItem, review_id).status, "kept_both")
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(self.tree(), expected)

    def dies_while_undoing(self, review_id, crash):
        now = self.opened.get(ReviewItem, review_id).resolved_at + 1
        self.opened.close()
        dying = Session(self.world.engine)
        try:
            if crash is None:
                review.undo(dying, self.world.photos, review_id, now, review.FileEffects())
            else:
                with mock.patch.object(paths, crash, side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    review.undo(dying, self.world.photos, review_id, now, review.FileEffects())
        finally:
            dying.close()

    def clean(self):
        opened = self.opened
        report = cleanup.clean(opened, self.world.photos, time.time() + cleanup.DROPPING_GRACE + 60, self.world.settings)
        opened.commit()
        return report

    def test_an_undo_that_dies_before_its_commit_leaves_no_copy_once_cleanup_runs(self):
        review_id, kept_id, found, moved, expected = self.adopted_then_reassigned(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        before, path = self.tree(), self.opened.get(MediaItem, kept_id).path
        for crash in ("carry_sidecar", "set_library_copy_aside", None):
            with self.subTest(dies_before=crash or "the commit"):
                self.dies_while_undoing(review_id, crash)
                self.assertTrue(found.is_file())
                self.assertEqual(paths.sidecar_of(found).is_file(), crash != "carry_sidecar")
                self.assertEqual(moved.exists(), crash is not None)
                report = self.clean()
                self.assertEqual((report.taken_back, report.restored), (1, 1 if crash is None else 0))
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.opened.get(MediaItem, kept_id).path, path)
                self.assertEqual(self.opened.get(ReviewItem, review_id).status, "kept_both")
        self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertEqual(self.tree(), expected)

    def test_an_undo_that_dies_once_the_sidecar_is_back_takes_the_sidecar_back_too(self):
        review_id, _, found, _, _ = self.adopted_then_reassigned(b"<x:xmpmeta>edited by you</x:xmpmeta>")
        before, real = self.tree(), os.link

        def dies_once_the_sidecar_is_there(origin, destination):
            real(origin, destination)
            if Path(destination) == paths.sidecar_of(found):
                raise KeyboardInterrupt

        with mock.patch.object(paths.os, "link", side_effect=dies_once_the_sidecar_is_there), self.assertRaises(KeyboardInterrupt):
            self.dies_while_undoing(review_id, None)
        self.assertTrue(paths.sidecar_of(found).is_file())
        self.assertEqual(self.clean().taken_back, 1)
        self.assertEqual(self.tree(), before)

    def test_a_committed_undo_whose_markers_and_set_aside_copy_were_left_is_finished_by_cleanup(self):
        review_id, _, _, moved, expected = self.adopted_then_reassigned()
        with mock.patch.object(paths, "clear_placing"), mock.patch.object(paths.SetAside, "finish"):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
        self.assertNotEqual(self.leftovers(), [])
        report = self.clean()
        self.assertEqual(report.taken_back, 0)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.tree(), expected)
        self.assertFalse(moved.exists())


class DecisionTests(ReviewCase):
    def test_the_decisions_list_filters_by_tier_person_and_export(self):
        status, body = self.call("GET", "/api/decisions")
        self.assertEqual(status, 200)
        self.assertEqual((body["total"], body["page"], body["page_size"]), (len(body["decisions"]), 0, 50))
        tiers = self.call("GET", "/api/decisions?tier=1")[1]["decisions"]
        self.assertTrue(tiers)
        self.assertTrue(all(row["tier"] == 1 for row in tiers))
        sams = self.call("GET", f"/api/decisions?person={self.world.ids['sam']}")[1]["decisions"]
        self.assertTrue(sams)
        self.assertTrue(all(row["person_id"] == self.world.ids["sam"] for row in sams))
        self.assertEqual(self.call("GET", "/api/decisions?export=999")[1]["decisions"], [])
        self.assertEqual(self.call("GET", "/api/decisions?page=1")[1]["decisions"], [])
        (pair,) = self.call("GET", "/api/decisions?tier=4")[1]["decisions"]
        self.assertEqual((pair["name"], pair["review_status"]), (PAIR_NAME, "pending"))

    def test_bad_filters_are_400(self):
        for query, message in (("tier=6", "tier must be a whole number"), ("person=x", "person must be a whole number"), ("page=-1", "page must be a whole number")):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", f"/api/decisions?{query}"), (400, {"error": message}))

    def test_reversing_a_tier_one_match_clears_the_flag(self):
        decision = self.decision_of("IMG_1001.JPG")
        phone = self.item_named("IMG_1001.JPG", "phone")
        self.assertTrue(phone.confirmed_in_google)
        unmatched = run.unmatched_count(self.opened, phone.person_id, NOW)
        status, body = self.call("POST", f"/api/decisions/{decision.id}/reverse")
        self.assertEqual(status, 200, body)
        self.assertIsNotNone(body["decision"]["reversed_at"])
        self.assertFalse(self.opened.get(MediaItem, phone.id).confirmed_in_google)
        self.assertEqual(run.unmatched_count(self.opened, phone.person_id, NOW), unmatched + 1)
        self.assertEqual(self.call("POST", f"/api/decisions/{decision.id}/reverse"), (409, {"error": "this decision is already reversed"}))

    def test_reversing_keeps_the_flag_while_another_tier_one_or_two_decision_confirms(self):
        decision = self.decision_of("IMG_1003.JPG")
        phone = self.item_named("IMG_1003.JPG", "phone")
        opened = self.opened
        opened.add(DedupeDecision(export_id=self.export.id, account_id=self.world.account, source_path="again/IMG_1003.JPG", person_id=phone.person_id,
                                  matched_item_id=phone.id, tier=1, reason="same SHA-1 as a phone item", decided_by="auto", decided_at=2.0))
        opened.commit()
        self.assertEqual(self.call("POST", f"/api/decisions/{decision.id}/reverse")[0], 200)
        self.assertTrue(self.opened.get(MediaItem, phone.id).confirmed_in_google)

    def test_a_pending_pair_is_decided_in_the_queue_not_reversed(self):
        decision = self.decision_of(PAIR_NAME)
        self.assertEqual(self.call("POST", f"/api/decisions/{decision.id}/reverse"),
                         (409, {"error": "this pair is waiting in the review queue; decide it there instead"}))
        self.assertIsNone(self.opened.get(DedupeDecision, decision.id).reversed_at)

    def test_reversing_a_decided_pair_never_sets_the_flag(self):
        self.call("POST", f"/api/review/{self.pending().id}/resolve", {"action": "keep_both"})
        before = self.confirmed()
        self.assertEqual(self.call("POST", f"/api/decisions/{self.decision_of(PAIR_NAME).id}/reverse")[0], 200)
        self.assertEqual(self.confirmed(), before)

    def test_a_missing_decision_is_404(self):
        for path in ("/api/decisions/999/reverse", "/api/decisions/x/reverse"):
            with self.subTest(path=path):
                self.assertEqual(self.call("POST", path), (404, {"error": "no such dedupe decision"}))


class MissingGpsTests(ReviewCase):
    def test_the_list_has_only_items_without_a_location_newest_first(self):
        status, body = self.call("GET", "/api/media?gps=none")
        self.assertEqual(status, 200)
        names = [row["name"] for row in body["media"]]
        self.assertNotIn(GOOGLE_ONLY_NAME, names)
        self.assertIn("IMG_2002.JPG", names)
        self.assertEqual(body["total"], len(names))
        times = [row["captured_utc"] for row in body["media"] if row["captured_utc"] is not None]
        self.assertEqual(times, sorted(times, reverse=True))
        self.assertIsNone(body["media"][-1]["captured_utc"])
        self.assertTrue(all(row["lat"] is None or row["lon"] is None for row in body["media"]))

    def test_the_list_filters_by_person_and_time(self):
        sam = self.world.ids["sam"]
        sams = self.call("GET", f"/api/media?gps=none&person={sam}")[1]["media"]
        self.assertTrue(sams)
        self.assertTrue(all(row["person_id"] == sam for row in sams))
        recent = self.call("GET", "/api/media?gps=none&from=1560000000&to=1570000000")[1]["media"]
        self.assertTrue(recent)
        self.assertTrue(all(1560000000 <= row["captured_utc"] < 1570000000 for row in recent))
        self.assertEqual(self.call("GET", "/api/media?gps=none&page=5")[1]["media"], [])

    def test_bad_filters_are_400(self):
        for query, message in (("", "gps=none is the only filter so far"), ("gps=exif", "gps=none is the only filter so far"),
                               ("gps=none&from=soon", "from must be a time in seconds"), ("gps=none&to=nan", "to must be a time in seconds"),
                               ("gps=none&to=1e20", "to must be a time in seconds"), ("gps=none&person=-2", "person must be a whole number")):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", f"/api/media?{query}"), (400, {"error": message}))


class PrivacyTests(ReviewCase):
    def test_review_actions_log_no_file_names_and_reply_no_absolute_paths(self):
        root = str(self.world.root)
        review_id = self.pending().id
        with no_leaks(self, PAIR_NAME, GOOGLE_ONLY_NAME, root):
            self.call("GET", "/api/review")
            self.call("GET", f"/api/review/{review_id}/thumb/library")
            self.call("GET", f"/api/review/{review_id}/thumb/export")
            self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
            self.call("POST", f"/api/review/{review_id}/undo")
            self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
            self.call("POST", f"/api/media/{self.item_named(GOOGLE_ONLY_NAME).id}/reassign", {"person_id": self.world.ids["sam"]})
            self.call("GET", "/api/review/999/thumb/library")
        with no_leaks(self, root, replies=[reply for reply in self.replies if not reply.startswith(b"\xff\xd8")]):
            self.call("GET", f"/api/review/{review_id}")
            self.call("GET", "/api/media?gps=none")
            self.call("GET", "/api/decisions")
        details = " ".join(f"{row.subject} {row.detail}" for row in self.opened.execute(select(Event)).scalars())
        for canary in (PAIR_NAME, GOOGLE_ONLY_NAME, root):
            self.assertNotIn(canary, details)


class LinkedHoldTests(ReviewCase):
    def setUp(self):
        super().setUp()
        self.secret = fixtures.make_jpeg(self.world.root / "jo" / "originals" / "secret.jpg", make="SecretMake", model="SecretModel")

    def outside_the_inbox(self):
        return tree(self.world.root, "_inbox")

    def rows(self):
        opened = self.opened
        return ([(row.id, row.person_id, row.path, row.sha1) for row in opened.execute(select(MediaItem).order_by(MediaItem.id)).scalars()],
                [(row.id, row.status, row.hold_path) for row in opened.execute(select(ReviewItem).order_by(ReviewItem.id)).scalars()],
                [(row.id, row.takeout_item_id, row.reversed_at) for row in opened.execute(select(DedupeDecision).order_by(DedupeDecision.id)).scalars()])

    def swapped_after_the_check(self):
        real = cleanup.hold_file

        def checked_then_swapped(photos, export, review_row):
            found = real(photos, export, review_row)
            if found is not None and not found.is_symlink():
                found.unlink()
                found.symlink_to(self.secret)
            return found

        return mock.patch.object(cleanup, "hold_file", side_effect=checked_then_swapped)

    def assert_shown_unheld(self, status, body):
        self.assertEqual(status, 200)
        self.assertEqual((body["export"]["held"], body["export"]["make"], body["export"]["bytes"]), (False, None, None))
        self.assertNotIn(b"SecretMake", self.replies[-1])
        self.assertNotIn(b"SecretModel", self.replies[-1])

    def test_a_hold_replaced_by_a_hard_link_to_an_original_shows_unheld(self):
        hold = self.hold()
        hold.unlink()
        os.link(self.secret, hold)
        self.assert_shown_unheld(*self.call("GET", f"/api/review/{self.pending().id}"))

    def test_a_hold_swapped_for_a_link_after_it_was_checked_shows_unheld(self):
        review_id = self.pending().id
        with self.swapped_after_the_check():
            self.assert_shown_unheld(*self.call("GET", f"/api/review/{review_id}"))

    def test_keep_both_refuses_a_hold_swapped_for_a_link_after_it_was_checked(self):
        review_id = self.pending().id
        before, rows = self.outside_the_inbox(), self.rows()
        with self.swapped_after_the_check():
            reply = self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
        self.assertEqual(reply, (409, {"error": "the held copy is a link or not a plain file, so it was not kept"}))
        self.assertEqual(self.outside_the_inbox(), before)
        self.assertEqual(self.rows(), rows)
        self.assertEqual(self.pending().status, "pending")

    def test_cleanup_never_trusts_a_hold_that_is_a_hard_link(self):
        review_row = self.pending()
        decision = self.opened.get(DedupeDecision, review_row.decision_id)
        hold = self.hold()
        self.assertTrue(cleanup.hold_is_safe(self.opened, self.world.photos, self.export, review_row, decision))
        self.assertIn(str(review_row.id), cleanup.verified_hashes(self.opened, self.world.photos, self.export))
        hold.unlink()
        os.link(self.secret, hold)
        self.assertFalse(cleanup.hold_is_safe(self.opened, self.world.photos, self.export, review_row, decision))
        self.assertNotIn(str(review_row.id), cleanup.verified_hashes(self.opened, self.world.photos, self.export))


class StagedTextTests(unittest.TestCase):
    def test_a_staged_sidecar_is_read_only_when_it_is_a_plain_file(self):
        import tempfile

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        photos = paths.Photos(root)
        staging = root / "_inbox/jo/export-1/staging"
        staging.mkdir(parents=True)
        (staging / "a.json").write_bytes(b'{"title": "a"}')
        secret = root / "secret.json"
        secret.write_bytes(b'{"title": "secret"}')
        (staging / "b.json").symlink_to(secret)
        os.link(secret, staging / "c.json")
        self.assertEqual(review.staged_text(photos, staging / "a.json"), '{"title": "a"}')
        self.assertIsNone(review.staged_text(photos, staging / "b.json"))
        self.assertIsNone(review.staged_text(photos, staging / "c.json"))


if __name__ == "__main__":
    unittest.main()


class DecidedByTests(ReviewCase):
    def sign_in_as(self, slug):
        opened = self.opened
        opened.get(Person, self.world.ids[slug]).email = f"{slug}@example.com"
        opened.merge(User(sub=slug, email=f"{slug}@example.com", email_verified=True))
        opened.commit()
        return mock.patch.object(auth, "LOCAL_OWNER", Principal("session", slug, f"{slug}@example.com", slug.title(), ()))

    def listed(self):
        return self.call("GET", "/api/review?status=kept_both")[1]["reviews"]

    def test_a_decision_names_the_person_who_made_it(self):
        review_id = self.pending().id
        with self.sign_in_as("sam"):
            status, body = self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
        self.assertEqual((status, body["review"]["decided_by_person_id"]), (200, self.world.ids["sam"]))
        self.assertEqual([row["decided_by_person_id"] for row in self.listed()], [self.world.ids["sam"]])
        with self.sign_in_as("jo"):
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/undo")[0], 200)
            self.assertEqual(self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})[1]["review"]["decided_by_person_id"], self.world.ids["jo"])
        self.assertEqual([row["decided_by_person_id"] for row in self.listed()], [self.world.ids["jo"]])

    def test_a_decision_by_someone_no_person_matches_has_no_name(self):
        review_id = self.pending().id
        with mock.patch.object(auth, "LOCAL_OWNER", Principal("session", "x", "nobody@example.com", "Nobody", ())):
            status, body = self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
        self.assertEqual((status, body["review"]["decided_by_person_id"]), (200, None))

    def test_a_decision_recorded_before_people_were_named_has_no_name(self):
        review_id = self.pending().id
        with self.sign_in_as("jo"):
            self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
        opened = self.opened
        opened.execute(select(Event).where(Event.type == "review_resolved")).scalar_one().detail = "keep_both"
        opened.commit()
        self.assertEqual([row["decided_by_person_id"] for row in self.listed()], [None])

    def test_a_reassigned_copy_names_the_person_who_moved_it(self):
        review_id = self.pending().id
        with self.sign_in_as("jo"):
            kept = self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})[1]["review"]
        with self.sign_in_as("sam"):
            status, _ = self.call("POST", f"/api/media/{kept['kept_item_id']}/reassign", {"person_id": self.world.ids["sam"]})
        self.assertEqual(status, 200)
        (row,) = self.listed()
        self.assertEqual((row["kept_person_id"], row["decided_by_person_id"]), (self.world.ids["sam"], self.world.ids["sam"]))

    def test_the_name_is_taken_from_the_latest_decision_by_id(self):
        review_id = self.pending().id
        with mock.patch.object(review_api, "now", return_value=NOW + 2 * DAY), self.sign_in_as("jo"):
            self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
            self.call("POST", f"/api/review/{review_id}/undo")
        with mock.patch.object(review_api, "now", return_value=NOW + DAY), self.sign_in_as("sam"):
            self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
        self.assertEqual([row["decided_by_person_id"] for row in self.listed()], [self.world.ids["sam"]])

    def test_two_people_with_one_email_or_an_unverified_email_give_nobody(self):
        review_id = self.pending().id
        opened = self.opened
        opened.get(Person, self.world.ids["jo"]).email = "shared@example.com"
        opened.get(Person, self.world.ids["sam"]).email = "shared@example.com"
        opened.commit()
        opened.add(User(sub="x", email="shared@example.com", email_verified=True))
        opened.commit()
        principal = Principal("session", "x", "shared@example.com", "Shared", ())
        with mock.patch.object(auth, "LOCAL_OWNER", principal):
            status, body = self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})
            self.assertEqual((status, body["review"]["decided_by_person_id"]), (200, None))
            self.call("POST", f"/api/review/{review_id}/undo")
        opened = self.opened
        opened.get(Person, self.world.ids["sam"]).email = None
        opened.get(User, "x").email_verified = False
        opened.commit()
        with mock.patch.object(auth, "LOCAL_OWNER", principal):
            body = self.call("POST", f"/api/review/{review_id}/resolve", {"action": "keep_both"})[1]
        self.assertIsNone(body["review"]["decided_by_person_id"])
