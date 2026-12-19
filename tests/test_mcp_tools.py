import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from darkroom.domain import backfill, managed_metadata, people
from darkroom.server import jobs, mcp
from darkroom.server.common import Request
from darkroom.storage import db, kept_log
from darkroom.storage.models import Event, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, Person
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


def sent(place, description):
    latitude, longitude = (HELD_LATITUDE_CANARY, HELD_LONGITUDE_CANARY) if place else (None, None)
    return managed_metadata.snapshot(managed_metadata.Intended("single", "IMAGE", 1_300_000_000.0, 0, "sidecar", latitude, longitude, "sidecar" if place else None,
                                                               description, "sidecar" if description is not None else None, (), None))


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
        sources = "".join(Path(path).read_text() for path in ("darkroom/server/jobs.py", "darkroom/domain/immich_watch.py", "darkroom/domain/pixels.py",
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
        self.assertEqual(set(exceptions), {"total", "by_state", "groups", "not_settled_differences"})
        self.assertEqual(exceptions["not_settled_differences"], [])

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
