import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import event as engine_events

from darkroom import dates
from darkroom.domain import backfill, managed_enrich, managed_metadata, people, pixel_causes
from darkroom.domain.ingest import offset_release, tick_steps
from darkroom.server import jobs, mcp
from darkroom.server.common import Request
from darkroom.storage import db, kept_log
from darkroom.storage.models import (DedupeDecision, Event, Export, ManagedBackfillDecision, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember,
                                     ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, MediaItem, Person, PixelCopy)
from tests.api_world import SECRET_KEY, ApiCase
from tests.privacy import no_leaks
from tests.shared import settings_from

IMMICH_ADMIN_CANARY = "immich-admin-key-canary-0123456789"
PERSON_KEY_CANARY = "person-immich-key-canary-0123456789"
RESEND_CANARY = "re_resend-key-canary-0123456789"
OIDC_SECRET_CANARY = "oidc-client-secret-canary-0123456789"
EMAIL_CANARY = "alerts-canary@example.test"
FILE_CANARY = "IMG_CANARY_20240101_0123.HEIC"
FOLDER_CANARY = "holiday-canary-folder"
CAPTION_TOKEN_CANARY = "bearer-token-canary-0123456789abcdef"
HELD_CAPTION_CANARY = "held-caption-canary-made-up"
HELD_ASSET_CANARY = "44444444-canary-4444-8444-444444444444"
HELD_TIME_CANARY = "2011-11-11T11:11:11+05:00"
HELD_LATITUDE_CANARY = 48.8583701
HELD_LONGITUDE_CANARY = 2.2944813
HELD_PATH_CANARY = "jo/google-only/held-path-canary/IMG_HELD_CANARY.HEIC"
HELD_CLOCK_CANARY = "2013-03-13T13:13:13"
ACCOUNT_CANARY = "pixel-account-canary@example.test"
EXPORT_CANARY = "takeout-export-canary-0123456789"
SHA1_CANARY = "5ca1ab1e" * 5
PLACEHOLDER = r"(?:\?|%\(\w+\)s|%s|\$\d+)(?:::\w+)?"
BREAKDOWNS = ("not_settled_differences", "not_settled_none_recorded", "backfill_not_settled_items", "unknown_offset_holds", "unusable_holds", "compound_conflicts",
              "enrichment_fill", "moved_photos")


def sent(place, description):
    latitude, longitude = (HELD_LATITUDE_CANARY, HELD_LONGITUDE_CANARY) if place else (None, None)
    return managed_metadata.snapshot(managed_metadata.Intended("single", "IMAGE", 1_300_000_000.0, 0, "sidecar", latitude, longitude, "sidecar" if place else None,
                                                               description, "sidecar" if description is not None else None, (), None))


def planned(kind="IMAGE", role="single", hold="unknown_offset"):
    taken, offset, source = (None, None, None) if hold is not None else (1_300_000_000.0, 0, "sidecar")
    return managed_metadata.snapshot(managed_metadata.Intended(role, kind, taken, offset, source, HELD_LATITUDE_CANARY, HELD_LONGITUDE_CANARY, "sidecar",
                                                               HELD_CAPTION_CANARY, "sidecar", (), hold))


def snapshot():
    return [{"name": "pixels.tend", "interval": 300.0, "hour": None, "next_due": 1_000_300.0, "started": 1_000_000.0, "finished": 1_000_012.5,
             "running": False, "wake_pending": False, "zone": "UTC"},
            {"name": "immich.reconcile", "interval": None, "hour": 3, "next_due": 1_086_400.0, "started": 999_000.0, "finished": None,
             "running": False, "wake_pending": True, "zone": "Europe/London"},
            {"name": "immich.check", "interval": 60.0, "hour": None, "next_due": 1_000_060.0, "started": None, "finished": None,
             "running": True, "wake_pending": False, "zone": "UTC"}]


class ToolCase(ApiCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.data = Path(data.name)
        browser = tempfile.TemporaryDirectory()
        self.addCleanup(browser.cleanup)
        self.extra_env = {"DARKROOM_DATA_DIR": data.name, "IMMICH_ADMIN_KEY": IMMICH_ADMIN_CANARY, "RESEND_API_KEY": RESEND_CANARY,
                          "ALERT_EMAIL_TO": EMAIL_CANARY, "IMMICH_URL": "https://immich.example", "DARKROOM_BROWSER_ROOT": browser.name}
        super().setUp()
        self.browser = Path(browser.name)
        self.keeper = kept_log.Keeper(self.data, "jobs")
        self.jobs = snapshot

    def tool(self, name, arguments=None):
        request = Request("POST", "/mcp", {}, {}, b"", self.settings, self.engine, jobs=self.jobs)
        reply = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}, request)
        text = reply["result"]["content"][0]["text"]
        self.replies.append(text.encode())
        return reply["result"], text

    def found(self, name, arguments=None):
        result, text = self.tool(name, arguments)
        self.assertNotIn("isError", result, text)
        return json.loads(text)


class JobsToolTests(ToolCase):
    def test_each_job_says_when_it_ran_whether_it_finished_and_its_newest_lines(self):
        self.keeper.keep(1_000_012.0, "pixel folders tended", {"placed": 3, "deferred": 1})
        self.keeper.keep(999_100.0, "job postponed: the database was busy", {"job": "immich.reconcile"})
        found = {job["name"]: job for job in self.found("jobs")["jobs"]}
        tend = found["pixels.tend"]
        self.assertEqual((tend["schedule"], tend["last_run"], tend["last_seconds"]), ("every 300 s", "finished", 12.5))
        self.assertEqual((tend["last_started"], tend["next_due"]), ("1970-01-12T13:46:40Z", "1970-01-12T13:51:40Z"))
        self.assertEqual(tend["last_result"]["fields"], {"placed": 3, "deferred": 1})
        reconcile = found["immich.reconcile"]
        self.assertEqual(reconcile["schedule"], "daily at 03:00 Europe/London")
        self.assertTrue(reconcile["last_run"].startswith("did not finish"))
        self.assertEqual(reconcile["last_log"]["event"], "job postponed: the database was busy")
        self.assertTrue(reconcile["woken"])
        self.assertEqual((found["immich.check"]["last_run"], found["immich.check"]["running"]), ("running", True))

    def test_without_the_scheduler_it_says_so(self):
        self.jobs = None
        self.assertEqual(self.found("jobs"), {"jobs": [], "note": mcp.NO_SCHEDULER})

    def test_the_result_events_are_the_ones_the_jobs_log(self):
        sources = "".join(Path(path).read_text() for path in ("darkroom/server/jobs.py", "darkroom/server/job_names.py", "darkroom/domain/immich_watch.py", "darkroom/domain/pixels.py",
                                                               "darkroom/domain/immich_reconcile.py", "darkroom/oidc.py"))
        for name, event in mcp.RESULT_EVENTS.items():
            with self.subTest(job=name):
                self.assertIn(f'"{event}"', sources)
                self.assertIn(f'"{name}"', sources)

    def test_the_scheduler_snapshot_has_what_the_tool_reads(self):
        scheduler = jobs.Scheduler("Europe/London")
        scheduler.every("a.tick", 60.0, lambda at: None, now=100.0)
        scheduler.daily_at("b.daily", 3, lambda at: None, now=100.0)
        found = {job["name"]: job for job in scheduler.snapshot()}
        self.assertEqual((found["a.tick"]["interval"], found["a.tick"]["next_due"], found["a.tick"]["started"], found["a.tick"]["running"]), (60.0, 100.0, None, False))
        self.assertEqual((found["b.daily"]["hour"], found["b.daily"]["zone"]), (3, "Europe/London"))


class LogsToolTests(ToolCase):
    def test_lines_come_newest_first_and_page_with_before(self):
        for index in range(5):
            self.keeper.keep(float(index + 1), "syncthing reconciled", {"n": index})
        found = self.found("logs", {"limit": 2, "search": "syncthing"})
        self.assertEqual([line["time"] for line in found["lines"]], [5.0, 4.0])
        self.assertEqual(found["lines"][0]["at"], "1970-01-01T00:00:05Z")
        found = self.found("logs", {"limit": 2, "before": found["older"]})
        self.assertEqual([line["time"] for line in found["lines"]], [3.0, 2.0])

    def test_bad_arguments_are_a_tool_error(self):
        for arguments in ({"limit": 0}, {"limit": 201}, {"limit": 1.5}, {"limit": True}, {"search": "x" * 201}, {"before": "soon"}):
            with self.subTest(arguments=arguments):
                result, _ = self.tool("logs", arguments)
                self.assertTrue(result["isError"])

    def test_paths_file_names_and_tokens_in_a_line_are_removed(self):
        photo = self.photos / "jo" / FOLDER_CANARY / FILE_CANARY
        with no_leaks(self, FILE_CANARY, FOLDER_CANARY, CAPTION_TOKEN_CANARY, str(self.photos), str(self.browser), replies=self.replies):
            self.keeper.keep(10.0, "copy failed", {"error": f"[Errno 2] No such file: '{photo}'"})
            self.keeper.keep(11.0, "download failed", {"error": f"{self.browser}/{FOLDER_CANARY}/takeout-001.zip unreadable", "name": FILE_CANARY})
            self.keeper.keep(12.0, "request failed", {"error": f"Authorization: Bearer {CAPTION_TOKEN_CANARY}"})
            found = self.found("logs")
        fields = [line["fields"] for line in found["lines"]]
        self.assertEqual(fields[2]["error"], f"[Errno 2] No such file: '{mcp.PATH_REMOVED}")
        self.assertEqual(fields[1]["name"], mcp.NAME_REMOVED)

    def test_no_part_of_a_library_path_survives_however_it_is_written(self):
        folder, file, place = "Summer canary holiday", "IMG canary 1234.JPG", "Paris (canary) été"
        canaries = ("Summer canary", "canary holiday", "IMG canary", "canary 1234", "Paris (canary", "canary) été")
        written = []
        for root in (self.photos, self.browser):
            path = f"{root}/jo/{folder}/{place}/{file}"
            written += [f"[Errno 2] No such file or directory: '{path}'", f'cannot open "{path}", skipped', f"cannot open {path}, skipped",
                        f"OSError({path!r})", json.dumps({"path": path}), f"{path}.", f"({path})", f"failed at {path}\nTraceback (most recent call last):",
                        f"[Errno 2] No such file or directory: \"{root}/jo/it's {folder}/{file}\""]
        with no_leaks(self, *canaries, str(self.photos), str(self.browser), replies=self.replies):
            for index, text in enumerate(written):
                self.keeper.keep(float(index + 1), "copy failed", {"error": text})
            self.keeper.keep(100.0, f"copy failed for {self.photos}/jo/{folder}", {"name": file, "other": f"{place}/{file}"})
            found = self.found("logs", {"limit": 200})
        self.assertEqual(len(found["lines"]), len(written) + 1)
        for line in found["lines"]:
            self.assertNotIn("canary", json.dumps(line, ensure_ascii=False))


class AreaToolTests(ToolCase):
    def test_pixels_syncthing_immich_and_exceptions_give_counts_and_states(self):
        person = self.person("Jo Example")
        account = self.account(person["id"])
        pixel = self.pixel(account["id"], name="Pixel A")
        with db.session(self.engine, writing=True) as opened:
            opened.add(Event(time=5.0, type="immich_reconciled", subject=person["slug"], detail="matched 3, new 1"))
        pixels = self.found("pixels")
        self.assertEqual([(item["pixel_id"], item["name"], item["paired"]) for item in pixels["pixels"]], [(pixel["id"], "Pixel A", False)])
        self.assertIn("queue", pixels["pixels"][0])
        self.assertEqual(pixels["tend"]["name"], "pixels.tend")
        syncthing = self.found("syncthing")
        self.assertIn("state", syncthing["transport"])
        self.assertEqual([item["pixel_id"] for item in syncthing["pixels"]], [pixel["id"]])
        immich = self.found("immich")
        self.assertTrue(immich["immich_configured"])
        jo = immich["people"][0]
        self.assertEqual((jo["key_saved"], jo["last_reconcile"]), (False, {"time": "1970-01-01T00:00:05Z", "outcome": "reconciled", "detail": "matched 3, new 1"}))
        self.assertEqual(immich["minute_check"]["last_run"], "running")
        exceptions = self.found("exceptions")
        self.assertEqual(set(exceptions), {"total", "by_state", "groups", *BREAKDOWNS})
        self.assertEqual([exceptions[name] for name in BREAKDOWNS], [[] for _ in BREAKDOWNS])

    def test_pixels_say_why_each_placed_copy_is_still_there_without_naming_a_photo_an_account_or_an_export(self):
        person = self.person("Jo Example")
        account = self.account(person["id"], email=ACCOUNT_CANARY)
        pixel = self.pixel(account["id"], name="Pixel A", people_ids=[person["id"]])
        with db.session(self.engine, writing=True) as opened:
            opened.add_all([MediaItem(id=number, person_id=person["id"], source="phone", path=f"jo-example/originals/{FOLDER_CANARY}/{number}-{FILE_CANARY}",
                                      sha1=SHA1_CANARY[:-1] + str(number), bytes=number * 100, indexed_at=1.0) for number in (1, 2, 3)])
            opened.add(Export(id=1, account_id=account["id"], kind="incremental", google_id=EXPORT_CANARY, created_at=2_000.0, status="imported"))
            opened.flush()
            opened.add_all([PixelCopy(pixel_id=pixel["id"], item_id=number, person_id=person["id"], state="placed", name=f"{FOLDER_CANARY}/{number}-{FILE_CANARY}",
                                      bytes=number * 100, sha1=SHA1_CANARY[:-1] + str(number), queued_at=1.0, placed_at=placed_at)
                            for number, placed_at in ((1, 1_000.0), (2, 1_000.0), (3, 3_000.0))])
            opened.add(DedupeDecision(export_id=1, account_id=account["id"], source_path=f"Takeout/{FILE_CANARY}", person_id=person["id"], matched_item_id=1, tier=1,
                                      reason="same bytes", decided_by="auto", decided_at=2_500.0))
        self.replies.clear()
        with no_leaks(self, FILE_CANARY, FOLDER_CANARY, ACCOUNT_CANARY, EXPORT_CANARY, SHA1_CANARY[:-1], replies=self.replies):
            (found,) = self.found("pixels")["pixels"]
        self.assertEqual(len(self.replies), 1)
        self.assertEqual({cause: counted for cause, counted in found["placed_copies"].items() if counted["copies"]},
                         {"ready": {"copies": 1, "bytes": 100}, "not_seen_since_export": {"copies": 1, "bytes": 200}, "no_export_since": {"copies": 1, "bytes": 300}})
        self.assertEqual(set(found["placed_copies"]), set(pixel_causes.CAUSES))
        self.assertEqual(found["pruned_copies"], {"removed": 0, "last_removed": None, "held_back": 0})
        self.assertEqual(found["takeout"], {"newest_export_created": "1970-01-01T00:33:20Z", "newest_imported_export_created": "1970-01-01T00:33:20Z",
                                            "exports_by_status": {"imported": 1}, "next_export_due": None})
        self.assertEqual((found["queue"]["placed"], found["people_ids"], found["syncthing_state"]), (3, [person["id"]], "not_syncing"))
        (listed,) = self.call("GET", "/api/pixels")[1]["pixels"]
        self.assertEqual(set(listed), {"id", "name", "syncthing_device_id", "google_account_id", "people_ids", "last_sync", "created", "queue"})

    def held(self, opened, number, hold, facts, raw=None, expected=None):
        opened.add(ManagedImportReceipt(id=number, intent_id=1, resource_key=f"backfill:media-item:{number}", compound_key=f"backfill:media-item:{number}",
                                        source_sha1="a" * 40, expected_bytes=5,
                                        expected_metadata=expected if expected is not None else json.dumps({"description": HELD_CAPTION_CANARY}),
                                        state="bytes_verified", asset_id=HELD_ASSET_CANARY, upload_outcome="created", verified_sha1="a" * 40, verified_bytes=5,
                                        bytes_verified_at=3.0, metadata_hold=hold, hold_facts=raw if raw is not None else json.dumps(facts), updated_at=float(number)))

    def test_exceptions_count_the_open_not_settled_holds_by_what_differs_and_by_how_much_without_naming_a_photo(self):
        person = self.person("Jo Example")
        time_and_offset = {"differs": ["capture_time", "offset"], "immich_taken": "2019-07-04T12:30:15+00:00", "immich_offset": 0,
                           "intended_taken": "2019-07-04T14:30:15+02:00", "intended_offset": 120}
        half_an_hour_off = time_and_offset | {"immich_taken": "2019-07-04T13:00:15+00:00"}
        place = {"differs": ["place"], "immich_taken": "2019-07-04T12:30:15+00:00", "immich_offset": 0, "intended_taken": HELD_TIME_CANARY, "intended_offset": 0}
        with db.session(self.engine, writing=True) as opened:
            opened.add(ManagedImportIntent(id=1, person_id=person["id"], export_id=None, kind="backfill", owner_id="11111111-1111-4111-8111-111111111111",
                                           resource_manifest="{}", created_at=1.0))
            opened.flush()
            for number, facts in enumerate((time_and_offset, time_and_offset, half_an_hour_off, place, place, place | {"differs": ["description", "place"]},
                                            {"differs": ["description", HELD_CAPTION_CANARY]}), start=1):
                self.held(opened, number, "not_settled", facts)
            self.held(opened, 8, "not_settled", None, raw="not json")
            self.held(opened, 9, "not_enriched", time_and_offset)
            self.held(opened, 10, "not_settled", place)
            opened.flush()
            opened.add(ManagedHoldResolution(receipt_id=10, hold="not_settled", action="accept", decided_at=4.0, state="recorded"))
        with no_leaks(self, HELD_CAPTION_CANARY, HELD_ASSET_CANARY, HELD_TIME_CANARY, "2019-07-04", replies=self.replies):
            exceptions = self.found("exceptions")
        self.assertEqual(exceptions["not_settled_differences"], [
            {"differs": "capture_time+offset", "time_gap": "under_1_hour", "offset_shift": "-2_hours", "google_has_place": None, "google_has_description": None, "count": 1},
            {"differs": "capture_time+offset", "time_gap": "under_1_minute", "offset_shift": "-2_hours", "google_has_place": None, "google_has_description": None, "count": 2},
            {"differs": "description+other", "time_gap": None, "offset_shift": None, "google_has_place": None, "google_has_description": None, "count": 1},
            {"differs": "description+place", "time_gap": None, "offset_shift": None, "google_has_place": None, "google_has_description": None, "count": 1},
            {"differs": "none_recorded", "time_gap": None, "offset_shift": None, "google_has_place": None, "google_has_description": None, "count": 1},
            {"differs": "place", "time_gap": None, "offset_shift": None, "google_has_place": None, "google_has_description": None, "count": 2}])
        held = {(group["type"], group["state"]): group["count"] for group in exceptions["groups"]}
        self.assertEqual(held[("not_settled", "needs_you")], sum(group["count"] for group in exceptions["not_settled_differences"]))

    def test_exceptions_split_the_open_not_settled_holds_by_whether_darkroom_sent_a_place_and_a_description_without_either(self):
        person = self.person("Jo Example")
        place = {"differs": ["place"], "immich_taken": "2019-07-04T12:30:15+00:00", "immich_offset": 0, "intended_taken": HELD_TIME_CANARY, "intended_offset": 0}
        with db.session(self.engine, writing=True) as opened:
            opened.add(ManagedImportIntent(id=1, person_id=person["id"], export_id=None, kind="backfill", owner_id="11111111-1111-4111-8111-111111111111",
                                           resource_manifest="{}", created_at=1.0))
            opened.flush()
            for number, expected in enumerate((sent(True, HELD_CAPTION_CANARY), sent(True, HELD_CAPTION_CANARY), sent(True, None), sent(False, "  "),
                                               sent(False, HELD_CAPTION_CANARY), "not json"), start=1):
                self.held(opened, number, "not_settled", place, expected=expected)
            self.held(opened, 7, "not_enriched", place, expected=sent(True, HELD_CAPTION_CANARY))
        canaries = (HELD_CAPTION_CANARY, HELD_ASSET_CANARY, HELD_TIME_CANARY, "48.85837", "2.294481")
        with no_leaks(self, *canaries, replies=self.replies):
            exceptions = self.found("exceptions")
        self.assertEqual([(group["google_has_place"], group["google_has_description"], group["count"]) for group in exceptions["not_settled_differences"]],
                         [(True, True, 2), (True, False, 1), (False, True, 1), (False, False, 1), (None, None, 1)])
        self.assertEqual({group["differs"] for group in exceptions["not_settled_differences"]}, {"place"})
        self.assertEqual({key for group in exceptions["not_settled_differences"] for key in group},
                         {"differs", "time_gap", "offset_shift", "google_has_place", "google_has_description", "count"})

    def test_immich_gives_each_persons_newest_backfill_diagnostics_as_counts(self):
        jo, sam = self.person("Jo Example"), self.person("Sam Example")
        with no_leaks(self, FILE_CANARY, PERSON_KEY_CANARY, IMMICH_ADMIN_CANARY, replies=self.replies):
            self.keeper.keep(1.0, "backfill pending causes", {"person": jo["id"], "refused_http_400": 9})
            self.keeper.keep(2.0, "backfill pending causes", {"person": jo["id"], "refused_http_400_quota": 4})
            self.keeper.keep(3.0, "backfill pending by kind", {"person": jo["id"], "refused_http_400_quota__video_mp": 4})
            self.keeper.keep(4.0, "backfill immich account", {"person": jo["id"], "read": "ok", "version": "v1.135.3", "quota": "limited",
                                                              "quota_bytes": 10, "used_bytes": 10, "free_bytes": 0, "over_quota": True})
            self.keeper.keep(5.0, "backfill pending age", {"person": sam["id"], "items": 2, "oldest_hours": 50, "under_3d": 2})
            self.keeper.keep(6.0, "backfill immich account", {"person": sam["id"], "read": "failed_http_403"})
            people = {person["person_id"]: person["backfill_diagnostics"] for person in self.found("immich")["people"]}
        self.assertEqual(people[jo["id"]]["causes"], {"at": "1970-01-01T00:00:02Z", "refused_http_400_quota": 4})
        self.assertEqual(people[jo["id"]]["by_kind"], {"at": "1970-01-01T00:00:03Z", "refused_http_400_quota__video_mp": 4})
        self.assertEqual(people[jo["id"]]["immich_account"]["over_quota"], True)
        self.assertEqual((people[jo["id"]]["by_size"], people[jo["id"]]["bytes_by_cause"], people[jo["id"]]["pending_age"]), (None, None, None))
        self.assertEqual(people[sam["id"]]["pending_age"], {"at": "1970-01-01T00:00:05Z", "items": 2, "oldest_hours": 50, "under_3d": 2})
        self.assertEqual(people[sam["id"]]["immich_account"], {"at": "1970-01-01T00:00:06Z", "read": "failed_http_403"})
        self.assertEqual(set(people[sam["id"]]), set(mcp.BACKFILL_DIAGNOSTICS.values()))

    def test_immich_gives_the_newest_count_of_held_live_photo_halves_and_says_what_each_cause_means(self):
        jo = self.person("Jo Example")
        held = {"items": 3, "live_partial__takeout__video__represented_by_phone_match": 2, "live_ambiguous__takeout__still__ambiguous_several_videos": 1}
        with no_leaks(self, FILE_CANARY, PERSON_KEY_CANARY, IMMICH_ADMIN_CANARY, replies=self.replies):
            self.keeper.keep(1.0, backfill.HELD_EVENT, {"person": jo["id"], "items": 9})
            self.keeper.keep(2.0, backfill.HELD_EVENT, {"person": jo["id"], **held})
            people = {person["person_id"]: person["backfill_diagnostics"] for person in self.found("immich")["people"]}
        self.assertEqual(people[jo["id"]]["held_live_halves"], {"at": "1970-01-01T00:00:02Z", **held})
        described = next(tool["description"] for tool in mcp.listed_tools() if tool["name"] == "immich")
        for code in ("held_live_halves", "<reason>__<source>__<half>__<cause>", *backfill.HELD_CAUSES):
            self.assertIn(code, described)

    def test_an_unknown_tool_is_a_tool_error(self):
        result, text = self.tool("delete_everything")
        self.assertTrue(result["isError"])
        self.assertIn("Unknown tool", text)


class ExceptionBreakdownTests(ToolCase):
    def setUp(self):
        super().setUp()
        self.jo = self.person("Jo Example")
        self.now = dates.utc_now().timestamp()
        with db.session(self.engine, writing=True) as opened:
            opened.add(ManagedImportIntent(id=1, person_id=self.jo["id"], export_id=None, kind="backfill", owner_id="11111111-1111-4111-8111-111111111111",
                                           resource_manifest="{}", created_at=1.0))

    def receipt(self, opened, number, hold, facts, expected=None, half=False, sent=False, attempts=0):
        key = f"media-item:{number}" if half else f"backfill:media-item:{number}"
        shape = ({"state": "bytes_verified", "asset_id": HELD_ASSET_CANARY, "upload_outcome": "created", "verified_sha1": "a" * 40, "verified_bytes": 5,
                  "bytes_verified_at": 3.0} if sent else {"state": "prepared"})
        opened.add(ManagedImportReceipt(id=number, intent_id=1, resource_key=key, compound_key=f"backfill-live:{number}" if half else key, source_sha1="a" * 40,
                                        expected_bytes=5, expected_metadata=planned() if expected is None else expected, metadata_hold=hold, send_attempts=attempts,
                                        hold_facts=facts if facts is None or isinstance(facts, str) else json.dumps(facts), updated_at=float(number), **shape))

    def decided(self, opened, receipt, hold, action, state, result=None, by=None):
        opened.add(ManagedHoldResolution(receipt_id=receipt, hold=hold, action=action, decided_at=4.0, state=state, result=result,
                                         applied_at=5.0 if state == "applied" else None, undone_at=6.0 if state == "undone" else None, decided_by_person_id=by))

    def item(self, opened, number, reason, receipt=None):
        opened.add(MediaItem(id=number, person_id=self.jo["id"], source="takeout", path=f"{HELD_PATH_CANARY}-{number}", sha1="a" * 40, bytes=5, indexed_at=1.0))
        opened.flush()
        opened.add(ManagedBackfillItem(id=number, person_id=self.jo["id"], item_id=number, outcome="exception", reason=reason, receipt_id=receipt,
                                       checked_at=2.0, since=2.0))

    def exceptions(self):
        canaries = (HELD_CAPTION_CANARY, HELD_ASSET_CANARY, HELD_CLOCK_CANARY, HELD_PATH_CANARY, "48.85837", "2.294481", "media-item", "backfill-live")
        with no_leaks(self, *canaries, replies=self.replies):
            return self.found("exceptions")

    def assertSumsToItsGroup(self, exceptions, breakdown, kind):
        listed = sum(group["count"] for group in exceptions["groups"] if group["type"] == kind and group["state"] == "needs_you")
        self.assertEqual(sum(row["count"] for row in exceptions[breakdown]), listed)

    def test_unknown_offset_holds_are_counted_by_their_facts_and_by_whether_the_offset_release_selects_them(self):
        clock = {"wall_clock": HELD_CLOCK_CANARY, "place_known": False}
        with db.session(self.engine, writing=True) as opened:
            self.receipt(opened, 1, "unknown_offset", clock | {"file_utc": 1_300_000_000, "google_utc": 0})
            self.receipt(opened, 2, "unknown_offset", clock | {"file_utc": 1_300_000_000.5, "google_utc": 0})
            self.receipt(opened, 3, "unknown_offset", {"wall_clock": HELD_CLOCK_CANARY, "place_known": True, "google_utc": -3_000_000_000.0})
            self.receipt(opened, 4, "unknown_offset", {"wall_clock": None, "google_utc": self.now + 10 * 86400}, half=True, attempts=1)
            self.receipt(opened, 5, "unknown_offset", {"wall_clock": None, "google_utc": 1_300_000_000.0}, expected=planned("VIDEO"))
            self.receipt(opened, 6, "unknown_offset", {"google_utc": HELD_CLOCK_CANARY}, expected="not json")
            self.receipt(opened, 7, "unknown_offset", None)
            self.receipt(opened, 8, "unknown_offset", "[1, 2]")
            self.receipt(opened, 9, "unknown_offset", {"wall_clock": HELD_CLOCK_CANARY, "google_utc": None, "place_known": "yes"})
            self.receipt(opened, 10, "unknown_offset", clock | {"file_utc": 1_300_000_000})
            self.receipt(opened, 11, "no_instant", {})
            opened.flush()
            self.decided(opened, 5, "unknown_offset", "use_google", "undone")
            self.decided(opened, 10, "unknown_offset", "use_google", "recorded")
            opened.add(Event(time=self.now - 1, type=offset_release.UNREADABLE_EVENT, subject="receipt 2", detail=offset_release.UNREADABLE_TEXT))
        exceptions = self.exceptions()
        stored = {"facts": "stored", "media_kind": "image", "role": "single", "sent_before": False, "newest_decision": "none"}
        unread = {"facts": "unreadable", "wall_clock": None, "file_utc": None, "google_time": None, "place_known": None, "media_kind": "image", "role": "single",
                  "sent_before": False, "newest_decision": "none", "offset_release": "not_due"}
        self.assertCountEqual(exceptions["unknown_offset_holds"], [
            stored | {"wall_clock": True, "file_utc": True, "google_time": "zero", "place_known": False, "offset_release": "due", "count": 1},
            stored | {"wall_clock": True, "file_utc": True, "google_time": "zero", "place_known": False, "offset_release": "resting", "count": 1},
            stored | {"wall_clock": True, "file_utc": False, "google_time": "before_1900", "place_known": True, "offset_release": "not_due", "count": 1},
            stored | {"wall_clock": False, "file_utc": False, "google_time": "in_the_future", "place_known": None, "role": "live_half", "sent_before": True,
                      "offset_release": "not_due", "count": 1},
            stored | {"wall_clock": False, "file_utc": False, "google_time": "usable", "place_known": None, "media_kind": "video", "newest_decision": "undone",
                      "offset_release": "due", "count": 1},
            stored | {"wall_clock": False, "file_utc": False, "google_time": "unreadable", "place_known": None, "media_kind": "unreadable",
                      "offset_release": "not_due", "count": 1},
            unread | {"facts": "none_stored", "count": 1}, unread | {"count": 1},
            stored | {"wall_clock": True, "file_utc": False, "google_time": "none", "place_known": None, "offset_release": "not_due", "count": 1}])
        self.assertSumsToItsGroup(exceptions, "unknown_offset_holds", "unknown_offset")

    def test_unusable_holds_are_counted_by_what_immich_said_and_by_their_newest_decision(self):
        with db.session(self.engine, writing=True) as opened:
            for number, kind in enumerate(("other_owner", "external", "offline", "unavailable", "not_visible", "other_bytes", HELD_CAPTION_CANARY), start=1):
                self.receipt(opened, number, "unusable", {"kind": kind}, expected=planned(hold=None), sent=True)
            self.receipt(opened, 8, "unusable", {}, expected=planned(hold=None), sent=True)
            self.receipt(opened, 9, "unusable", None, expected=planned("VIDEO", "live_video", None), half=True, sent=True)
            self.receipt(opened, 10, "unusable", "not json", expected=planned(hold=None), sent=True)
            self.receipt(opened, 11, "unusable", {"kind": "other_owner"}, expected=planned(hold=None), sent=True)
            self.receipt(opened, 12, "unusable", {"kind": "other_owner"}, expected=planned(hold=None), sent=True)
            self.receipt(opened, 13, "unusable", {"kind": "offline"}, expected=planned(hold=None), sent=True)
            self.receipt(opened, 14, "unusable", {"kind": "offline"}, expected=planned(hold=None), sent=True)
            for number, link in enumerate(("still_not_linked", "linked_video_unusable", "sent_video_missing", HELD_CAPTION_CANARY), start=15):
                self.receipt(opened, number, "unusable", {"kind": "unavailable", "link": link}, expected=planned(role="live_still", hold=None), half=True, sent=True)
            opened.flush()
            self.decided(opened, 11, "unusable", "recheck", "superseded", "still_unusable", by=self.jo["id"])
            self.decided(opened, 12, "unusable", "skip", "undone")
            self.decided(opened, 12, "unusable", "recheck", "superseded", "rehold:declined")
            self.decided(opened, 14, "unusable", "recheck", "recorded")
        exceptions = self.exceptions()
        plain = {"role": "single", "media_kind": "image", "decided_by": "none", "action": None, "result": None, "count": 1}
        self.assertCountEqual(exceptions["unusable_holds"], [
            *(plain | {"custody": kind} for kind in ("external", "unavailable", "not_visible", "other_bytes", "other", "unreadable")),
            plain | {"custody": "offline", "count": 2},
            plain | {"custody": "other_owner"}, plain | {"custody": "none_recorded"},
            plain | {"custody": "none_recorded", "role": "live_half", "media_kind": "video"},
            *(plain | {"custody": link, "role": "live_half"} for link in ("still_not_linked", "linked_video_unusable", "sent_video_missing", "unavailable")),
            plain | {"custody": "other_owner", "decided_by": "person", "action": "recheck", "result": "still_unusable"},
            plain | {"custody": "other_owner", "decided_by": "automatic", "action": "recheck", "result": "rehold"}])
        self.assertSumsToItsGroup(exceptions, "unusable_holds", "unusable")

    def test_not_settled_holds_with_no_difference_recorded_say_whether_any_facts_were_stored_and_backfill_items_name_their_receipt(self):
        with db.session(self.engine, writing=True) as opened:
            for number, facts in enumerate((None, "not json", {}, {"differs": []}, {"differs": HELD_CAPTION_CANARY}, {"differs": ["place"]}), start=1):
                self.receipt(opened, number, "not_settled", facts, sent=True)
            self.receipt(opened, 7, "not_settled", {"differs": []}, half=True, sent=True)
            self.receipt(opened, 20, None, None, sent=True)
            self.receipt(opened, 21, "mismatch", None, sent=True)
            self.receipt(opened, 22, "not_linked_later", None, sent=True)
            self.receipt(opened, 23, "not_settled", {"differs": ["place"]}, sent=True)
            opened.flush()
            for number, receipt in ((30, None), (31, 20), (32, 21), (33, 22), (34, 23), (35, None)):
                self.item(opened, number, "not_settled", receipt)
            self.item(opened, 36, "pending")
        exceptions = self.exceptions()
        self.assertCountEqual(exceptions["not_settled_none_recorded"], [
            {"facts": "none_stored", "role": "single", "count": 1}, {"facts": "unreadable", "role": "single", "count": 2},
            {"facts": "no_differs", "role": "single", "count": 1}, {"facts": "empty_differs", "role": "single", "count": 1},
            {"facts": "empty_differs", "role": "live_half", "count": 1}])
        unrecorded = sum(row["count"] for row in exceptions["not_settled_differences"] if row["differs"] == "none_recorded")
        self.assertEqual(sum(row["count"] for row in exceptions["not_settled_none_recorded"]), unrecorded)
        self.assertCountEqual(exceptions["backfill_not_settled_items"], [
            {"receipt_state": "no_receipt", "receipt_hold": None, "count": 2}, {"receipt_state": "bytes_verified", "receipt_hold": None, "count": 1},
            {"receipt_state": "bytes_verified", "receipt_hold": "mismatch", "count": 1}, {"receipt_state": "bytes_verified", "receipt_hold": "other", "count": 1}])
        self.assertSumsToItsGroup(exceptions, "backfill_not_settled_items", "backfill_not_settled")

    def test_compound_conflicts_are_counted_by_the_path_that_wrote_them_their_compound_what_was_sent_and_the_owners_choice(self):
        with db.session(self.engine, writing=True) as opened:
            self.receipt(opened, 40, None, None, sent=True)
            for number, attempts in ((42, 0), (43, 0), (44, 1), (45, 0)):
                opened.add(ManagedImportReceipt(id=number, intent_id=1, resource_key=f"media-item:{number}", compound_key=f"backfill-live:{number // 2}",
                                                source_sha1="a" * 40, expected_bytes=5, expected_metadata=planned(hold=None), state="prepared", send_attempts=attempts,
                                                updated_at=1.0))
            for number, hold in ((1, "compound_conflict"), (2, None)):
                opened.add(ManagedCompound(id=number, intent_id=1, compound_key=f"backfill-live:{20 + number}", kind="live_photo", hold=hold, frozen_at=1.0))
            opened.flush()
            for compound, number, role in ((1, 42, "live_still"), (1, 43, "live_video"), (2, 44, "live_still"), (2, 45, "live_video")):
                opened.add(ManagedCompoundMember(compound_id=compound, intent_id=1, resource_key=f"media-item:{number}", role=role, source_sha1="a" * 40,
                                                 expected_bytes=5))
            for number, receipt in ((40, 40), (41, 40), (42, 42), (43, 43), (44, 44), (45, 45), (46, None)):
                self.item(opened, number, "compound_conflict", receipt)
            opened.flush()
            for number, action in ((42, "new_live"), (43, "accept_parts")):
                opened.add(ManagedBackfillDecision(backfill_item_id=number, action=action, prior_reason="compound_conflict", prior_since=2.0, decided_at=3.0))
        exceptions = self.exceptions()
        self.assertCountEqual(exceptions["compound_conflicts"], [
            {"written_by": "copied_pair", "compound_held_as_conflict": False, "sent_before": True, "owner_choice": "none", "count": 2},
            {"written_by": "pair_preflight", "compound_held_as_conflict": True, "sent_before": False, "owner_choice": "new_live", "count": 1},
            {"written_by": "pair_preflight", "compound_held_as_conflict": True, "sent_before": False, "owner_choice": "accept_parts", "count": 1},
            {"written_by": "pair_preflight", "compound_held_as_conflict": False, "sent_before": True, "owner_choice": "none", "count": 2}])
        self.assertSumsToItsGroup(exceptions, "compound_conflicts", "backfill_compound_conflict")
        self.assertIn({"kind": "backfill", "type": "backfill_compound_conflict", "state": "on_it", "source": "backfill", "count": 1}, exceptions["groups"])

    def test_what_the_enrichment_fill_leaves_alone_is_counted_by_reason_and_every_reason_is_described(self):
        with db.session(self.engine, writing=True) as opened:
            for number, half in ((50, False), (51, False), (52, True)):
                self.receipt(opened, number, "not_settled", {"differs": ["place"]}, expected=planned(hold=None), half=half, sent=True)
            self.receipt(opened, 53, "not_enriched", {"differs": ["place"]}, expected=planned(hold=None), sent=True)
            opened.flush()
            opened.get(ManagedImportReceipt, 51).upload_outcome = "duplicate"
        group = {"hold": "not_settled", "upload_outcome": "created", "enrichment_state": None, "count": 1}
        self.assertCountEqual(self.exceptions()["enrichment_fill"], [group | {"fill": "no_usable_key", "count": 2}, group | {"fill": "no_usable_key", "upload_outcome": "duplicate"},
                                                                     group | {"fill": "no_usable_key", "hold": "not_enriched"}])
        with db.session(self.engine, writing=True) as opened:
            jo = opened.get(Person, self.jo["id"])
            jo.immich_user_id, jo.immich_api_key_sealed = "11111111-1111-4111-8111-111111111111", people.seal_key(PERSON_KEY_CANARY, SECRET_KEY)
        with no_leaks(self, PERSON_KEY_CANARY, "11111111-1111", replies=self.replies):
            found = self.exceptions()["enrichment_fill"]
        self.assertCountEqual(found, [group | {"fill": "would_be_planned"}, group | {"fill": "would_be_planned", "upload_outcome": "duplicate"},
                                      group | {"fill": "live_photo_half"}, group | {"fill": "outcome_not_filled", "hold": "not_enriched"}])
        described = next(tool["description"] for tool in mcp.listed_tools() if tool["name"] == "exceptions")
        self.assertEqual(tuple(mcp.FILL_REASONS), managed_enrich.FILL_REASONS)
        for word in ("enrichment_fill", "upload_outcome", "enrichment_state", *managed_enrich.FILL_REASONS):
            self.assertIn(word, described)


    def crowd(self, opened, start, count):
        for number in range(start, start + 10 * count, 10):
            self.receipt(opened, number + 1, "unknown_offset", {"wall_clock": None, "google_utc": None})
            self.receipt(opened, number + 2, "unusable", {"kind": "offline"}, expected=planned(hold=None), sent=True)
            self.receipt(opened, number + 3, "mismatch", None, sent=True)
            for half, attempts in ((number + 4, 0), (number + 5, 1)):
                opened.add(ManagedImportReceipt(id=half, intent_id=1, resource_key=f"media-item:{half}", compound_key=f"backfill-live:{number}", source_sha1="a" * 40,
                                                expected_bytes=5, expected_metadata=planned(hold=None), state="prepared", send_attempts=attempts, updated_at=1.0))
            opened.add(ManagedCompound(id=number, intent_id=1, compound_key=f"backfill-live:{number}", kind="live_photo", hold="compound_conflict", frozen_at=1.0))
            opened.flush()
            for half, role in ((number + 4, "live_still"), (number + 5, "live_video")):
                opened.add(ManagedCompoundMember(compound_id=number, intent_id=1, resource_key=f"media-item:{half}", role=role, source_sha1="a" * 40, expected_bytes=5))
            self.decided(opened, number + 1, "unknown_offset", "use_google", "undone")
            self.decided(opened, number + 1, "unknown_offset", "use_google", "superseded")
            self.decided(opened, number + 2, "unusable", "skip", "undone")
            self.decided(opened, number + 2, "unusable", "recheck", "superseded", "still_unusable")
            self.item(opened, number + 3, "not_settled", number + 3)
            self.item(opened, number + 4, "compound_conflict", number + 4)
            self.item(opened, number + 5, "compound_conflict", number + 5)
            opened.flush()
            opened.add(ManagedBackfillDecision(backfill_item_id=number + 4, action="accept_parts", prior_reason="compound_conflict", prior_since=2.0, decided_at=3.0))
            opened.add(ManagedBackfillDecision(backfill_item_id=number + 4, action="new_live", prior_reason="compound_conflict", prior_since=2.0, decided_at=3.0))

    def looked_up_a_few_at_a_time(self):
        widest: dict[str, int] = {}

        def remember(_connection, _cursor, statement, *_rest):
            for column, listed in re.findall(rf"([\w.]+) IN \(({PLACEHOLDER}(?:, {PLACEHOLDER})*)\)", statement):
                widest[column] = max(widest.get(column, 0), listed.count(", ") + 1)
        engine_events.listen(self.engine, "before_cursor_execute", remember)
        try:
            with mock.patch.object(tick_steps, "ROWS_AT_A_TIME", 2):
                found = self.exceptions()
        finally:
            engine_events.remove(self.engine, "before_cursor_execute", remember)
        return {name: found[name] for name in BREAKDOWNS}, widest

    def test_the_breakdowns_look_their_rows_up_a_few_at_a_time_however_many_are_listed(self):
        with db.session(self.engine, writing=True) as opened:
            self.crowd(opened, 100, 3)
        whole = self.exceptions()
        few, widest = self.looked_up_a_few_at_a_time()
        self.assertEqual(few, {name: whole[name] for name in BREAKDOWNS})
        with db.session(self.engine, writing=True) as opened:
            self.crowd(opened, 200, 4)
        more, widest_with_more = self.looked_up_a_few_at_a_time()
        self.maxDiff = None
        self.assertEqual(widest_with_more, widest)
        self.assertEqual(more["unknown_offset_holds"], [{"facts": "stored", "wall_clock": False, "file_utc": False, "google_time": "none", "place_known": None,
                                                         "media_kind": "image", "role": "single", "sent_before": False, "newest_decision": "superseded",
                                                         "offset_release": "not_due", "count": 7}])
        self.assertEqual(more["unusable_holds"], [{"custody": "offline", "role": "single", "media_kind": "image", "decided_by": "automatic", "action": "recheck",
                                                   "result": "still_unusable", "count": 7}])
        self.assertEqual(more["backfill_not_settled_items"], [{"receipt_state": "bytes_verified", "receipt_hold": "mismatch", "count": 7}])
        self.assertCountEqual(more["compound_conflicts"], [
            {"written_by": "pair_preflight", "compound_held_as_conflict": True, "sent_before": True, "owner_choice": "new_live", "count": 7},
            {"written_by": "pair_preflight", "compound_held_as_conflict": True, "sent_before": True, "owner_choice": "none", "count": 7}])


class SettingsToolTests(ToolCase):
    def test_settings_show_secrets_only_as_set_or_not_set(self):
        person = self.person("Jo Example")
        with db.session(self.engine, writing=True) as opened:
            found = opened.get(Person, person["id"])
            found.immich_user_id = "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"
            found.immich_api_key_sealed = people.seal_key(PERSON_KEY_CANARY, SECRET_KEY)
        canaries = (IMMICH_ADMIN_CANARY, PERSON_KEY_CANARY, RESEND_CANARY, EMAIL_CANARY, SECRET_KEY)
        with no_leaks(self, *canaries, replies=self.replies):
            found = self.found("settings")
            immich = self.found("immich")
        configuration = found["configuration"]
        self.assertEqual((configuration["immich_admin_key"], configuration["resend_api_key"], configuration["alert_email_to"]), ("set", "set", "set"))
        self.assertEqual((configuration["oidc_client_secret"], configuration["sign_in"]), ("not set", "none (DARKROOM_ALLOW_NO_AUTH)"))
        self.assertEqual(configuration["secret_key"], self.settings.key_origin)
        self.assertTrue(immich["people"][0]["key_saved"])

    def test_an_oidc_client_secret_is_never_shown(self):
        self.settings = settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", OIDC_CLIENT_SECRET=OIDC_SECRET_CANARY,
                                      OIDC_ALLOWED_EMAILS=EMAIL_CANARY, DARKROOM_DATA_DIR=str(self.data))
        with no_leaks(self, OIDC_SECRET_CANARY, EMAIL_CANARY, replies=self.replies):
            found = self.found("settings")
        self.assertEqual((found["configuration"]["oidc_client_secret"], found["configuration"]["oidc_allowed_emails"]), ("set", "1 listed"))


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.request = Request("POST", "/mcp", {}, {}, b"", settings_from())

    def test_initialize_answers_a_known_version_and_falls_back_to_the_newest(self):
        for asked, answered in (("2025-03-26", "2025-03-26"), ("1999-01-01", mcp.PROTOCOL_VERSIONS[0])):
            with self.subTest(asked=asked):
                reply = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": asked}}, self.request)
                self.assertEqual(reply["result"]["protocolVersion"], answered)
                self.assertEqual(reply["result"]["capabilities"], {"tools": {"listChanged": False}})

    def test_unknown_methods_and_bad_params_are_json_rpc_errors(self):
        self.assertEqual(mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, self.request)["error"]["code"], -32601)
        self.assertEqual(mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": []}, self.request)["error"]["code"], -32602)
        self.assertEqual(mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": 3}}, self.request)["error"]["code"], -32602)
        self.assertIsNone(mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, self.request))

    def test_every_tool_but_run_job_is_read_only_and_none_takes_unexpected_arguments(self):
        for tool in mcp.listed_tools():
            with self.subTest(tool=tool["name"]):
                self.assertEqual(tool["annotations"]["readOnlyHint"], tool["name"] != "run_job")
                self.assertFalse(tool["annotations"]["openWorldHint"])
                self.assertFalse(tool["inputSchema"]["additionalProperties"])

    def test_a_long_reply_is_cut(self):
        with mock.patch.object(mcp, "MAX_TEXT", 40):
            text = mcp.call_tool("jobs", {}, self.request)
        self.assertTrue(text.startswith('{"jobs":[],"note":"The scheduler'))
        self.assertIn("cut at 40 characters", text)


if __name__ == "__main__":
    unittest.main()
