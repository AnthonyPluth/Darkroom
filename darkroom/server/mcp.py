from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from darkroom import monitoring, oidc
from darkroom.config import demo_allowed, no_auth_allowed
from darkroom.domain import app_settings, backfill, browser_jobs, diagnostics, exceptions, exports, managed_enrich, pixel_causes, review
from darkroom.server.api import logs as logs_api
from darkroom.server.common import Request, engine_of, now
from darkroom.server.job_names import RUN_NOW_JOB
from darkroom.storage import db, kept_log
from darkroom.storage.models import Person

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_TEXT = 200_000
DEFAULT_LINES = 50
MAX_LINES = 200
LONGEST_SEARCH = logs_api.LONGEST_FILTER
PATH_REMOVED = "[path removed]"
NAME_REMOVED = "[file name removed]"
MEDIA_NAME = re.compile(r"[^\n'\"=]*\.(?:jpe?g|jfif|heic|heif|hif|png|gif|webp|avif|tiff?|bmp|dng|cr2|cr3|nef|arw|orf|rw2|raf|raw|mov|mp4|m4v|3gp|avi|mkv|mts|m2ts|webm|aae|xmp|json)\b", re.IGNORECASE)
NO_SCHEDULER = "The scheduler isn't running in this process (Darkroom's jobs run only in `run.py serve`)."
UNREADABLE_LOGS = logs_api.UNREADABLE
RESULT_EVENTS = {
    "pixels.tend": "pixel folders tended",
    "immich.reconcile": "immich reconcile finished",
    "immich.check": "immich changed since the last reconcile; reconciling now",
    "cleanup": "inbox cleaned",
    "third_copies": "third copies removed",
    "sessions.recheck": "sessions rechecked",
}
SWITCH = "Let assistants run jobs"
SWITCH_OFF = (f"Assistants can't start jobs in this Darkroom: {SWITCH} is off. A member can turn it on in Darkroom under Settings, Assistants. "
              "The read tools still work.")
NO_PERSON = ("This connection can't start jobs: Darkroom can't match the member who approved it to a person (Darkroom runs without sign-in, or "
             "no person in People has that member's verified email). The read tools still work. To start jobs, approve the assistant again while "
             "signed in as a member who is a person in People.")
NO_SUCH_JOB = "job is one of {jobs}."
JOBS = {
    "run_all_now": "Run all now on the Exceptions page: every photo Darkroom is on runs again; the run-now job runs each backfill photo itself, one at a time and straight away, never as the person's backfill batch, and wakes no other job",
    "check_exports_now": "Check exports now on the Exports page: asks Google for each connected account's export status",
}
BACKFILL_DIAGNOSTICS = {"backfill pending causes": "causes", "backfill pending by kind": "by_kind", "backfill pending by size": "by_size",
                        "backfill pending bytes": "bytes_by_cause", "backfill pending age": "pending_age", "backfill pending outside the batch": "outside_batch",
                        "backfill immich account": "immich_account", backfill.HELD_EVENT: "held_live_halves", backfill.MOTION_EVENT: "held_motion_clips"}
FILL_REASONS = {
    managed_enrich.PERSON_OFF: "filling is turned off for the person",
    managed_enrich.PERSON_PAUSED: "filling is paused for the person",
    managed_enrich.IMMICH_NOT_SET_UP: "Darkroom has no Immich address",
    managed_enrich.NO_USABLE_KEY: "no Immich user and key is saved for the person, or the key can't be opened or used",
    managed_enrich.KEY_MAY_NOT_EDIT: "the alert that the person's Immich key can't edit photos is open",
    managed_enrich.OTHER_IMMICH_OWNER: "it was sent for another Immich user than the person has now",
    managed_enrich.NOT_BYTES_VERIFIED: "Immich's copy is not proven to hold its bytes",
    managed_enrich.LIVE_PHOTO_HALF: "it is one half of a Live Photo, which is never filled",
    managed_enrich.OPEN_DECISION: "a decision on it is still being carried out",
    managed_enrich.OUTCOME_NOT_FILLED: "its hold is never filled for that upload_outcome",
    managed_enrich.UNREADABLE_METADATA: "the metadata Darkroom recorded for it can't be read",
    managed_enrich.NOTHING_TO_PLAN: "that metadata has nothing the fill may send, such as a time whose offset nothing proves and no place",
    managed_enrich.ALREADY_PLANNED: "it already has a fill that was not cancelled, whose state is enrichment_state",
    managed_enrich.WOULD_BE_PLANNED: f"nothing stops it: the next runs read it in Immich, at most {managed_enrich.READS_PER_RUN} a run, or join it to a fill of the same photo",
}
ENRICHMENT_FILL = ("enrichment_fill counts what the fill of a capture time and place that Immich lacks does with every photo held as not_settled or not_enriched, for "
                   "everyone together, those with an open decision too, so it can count more than need you: by hold, upload_outcome (created, Darkroom's own upload; "
                   "duplicate, Immich already had it or the upload was found again after an uncertain answer; none, no answer yet), enrichment_state (the state of its "
                   "fill, or null) and fill, the first of these that applies: " + "; ".join(f"{code} ({text})" for code, text in FILL_REASONS.items())
                   + ". It asks Immich nothing, so whether Immich still lacks a value is not known here. ")
HELD_LIVE_HALVES = ("held_live_halves counts the person's photos held as live_partial or live_ambiguous, as the newest batch found them (all are in Needs you except those counted as "
                    "transferred, which are no longer listed): items (how many), "
                    "and one count per <reason>__<source>__<half>__<cause>, where reason is live_partial or live_ambiguous, source is phone, takeout or other, "
                    "half is still, video or other (from the file's kind), and cause is the first thing, in the order the backfill applies them, that keeps it held, "
                    "so the counts add up to items: " + "; ".join(f"{code} ({text})" for code, text in backfill.HELD_CAUSES.items()) + ". ")
HELD_MOTION_CLIPS = ("held_motion_clips counts the person's motion-photo video clips held as live_partial (in Needs you, except those counted as transferred) with a recorded motion outcome "
                     "(covered, differs or not_extracted), as the newest batch left them after its motion-clip step: items (how many), and one count per "
                     "<motion>__<still>__<cause>, where motion is the recorded outcome, still is the state of the still a covered clip's row names, or, "
                     "for a differs or not_extracted clip, of the one still of its export in its folder named with it whose row records the same outcome, "
                     "or else how its still was found; a differs or not_extracted clip goes alone on its recorded result whether or not a still is found, and waits only "
                     "while the backfill has still to try the one still found (" +
                     "; ".join(f"{code}: {text}" for code, text in backfill.MOTION_STILLS.items() if not code.startswith("held_")) +
                     "; held_<reason>: the still is held with that reason), and cause is the first thing that keeps the clip held, so the counts add up to items: " +
                     "; ".join(f"{code} ({text})" for code, text in backfill.MOTION_CAUSES.items()) + ". ")
PLACED_COPIES = ("placed_copies says why the copies placed in the Pixel's folder have not left it: copies and bytes for each cause. Each copy counts once, under the first cause "
                 "that applies, so they add up to the queue's placed. The tend deletes a placed copy only on a confirming match: the Takeout of the Google account the Pixel "
                 "uploads to has that person's photo, matched automatically by the same bytes, or by the same capture time, camera and dimensions (a possible match in review, one a "
                 "person decided, one since reversed, and one in another account do not count). An always-sent copy (as for a photo that arrives in Immich from the phone) also "
                 "needs its photo in an export created since the copy was placed. The causes: "
                 + "; ".join(f"{cause} ({text})" for cause, text in pixel_causes.CAUSES.items()) + ". ")
PRUNED_AND_TAKEOUT = ("pruned_copies counts the copies the tend deleted after they had been placed (removed, and last_removed, when the newest one went, null if none) and, not part of "
                      "that count, held_back, those never placed because Google already had the photo. takeout is about the Google account the Pixel uploads to: when its newest "
                      "export was created, when its newest imported one was, how many of its exports are in each status, and when the next scheduled one is due (null when "
                      "no schedule is recorded or it has ended). Counts, sizes and times only.")
NEVER = ("cleanup", "third_copies", "immich.check", "immich.reconcile", "pixels.tend", "enrichment")
INSTRUCTIONS = (
    "A Darkroom photo service, used as the member who connected you. You can read its kept logs, its scheduled jobs, each Pixel's queue and "
    f"Syncthing connection, each person's Immich reconcile and backfill, the Exceptions counts and the settings. Once a member turns on {SWITCH} "
    "under Settings, Assistants, run_job starts one of a few jobs a person can start (Run all now, Check exports now): ask the person before each one. You can never leave a photo out of Immich, delete anything or change a setting; "
    "when that is needed, tell the person what to do in Darkroom. Counts and states only: never photos, file names, captions, faces, places, keys "
    "or tokens. Times are UTC (ISO 8601). To debug, start with jobs (what ran, when, whether it finished and its last log line), then search the "
    "logs for that job or event, then the area's own tool.")

Tool = Callable[[Request, dict[str, Any]], Any]


class ToolError(Exception):
    pass


def schema(props: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props or {}, "additionalProperties": False}


def without_paths(text: str, roots: tuple[str, ...]) -> str:
    for root in roots:
        text = re.sub(re.escape(root) + r"(?![^/\s\"'])[\s\S]*", PATH_REMOVED, text)
    return MEDIA_NAME.sub(NAME_REMOVED, text)


def roots_of(request: Request) -> tuple[str, ...]:
    given = (request.settings.photos_root, request.settings.browser_root)
    return tuple(sorted({str(root).rstrip("/") for root in given if root is not None} - {""}, key=len, reverse=True))


def cleaned(value: Any, roots: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return without_paths(monitoring.scrub(value), roots)
    if isinstance(value, dict):
        return {str(key): cleaned(item, roots) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [cleaned(item, roots) for item in value]
    return value


def whole(args: dict[str, Any], name: str, default: int, least: int, most: int) -> int:
    raw = args.get(name)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool) or not isinstance(raw, int | float) or (isinstance(raw, float) and not raw.is_integer()) or not least <= raw <= most:
        raise ToolError(f"{name} must be a whole number from {least} to {most}.")
    return int(raw)


def log_view(line: kept_log.Line) -> dict[str, object]:
    return dict(logs_api.line_view(line)) | {"at": diagnostics.when(line.time)}


def read_logs(request: Request, args: dict[str, Any]) -> Any:
    search = args.get("search") or ""
    if not isinstance(search, str) or len(search) > LONGEST_SEARCH:
        raise ToolError(f"search is text of at most {LONGEST_SEARCH} characters.")
    limit = whole(args, "limit", DEFAULT_LINES, 1, MAX_LINES)
    before = args.get("before")
    if before is not None and (isinstance(before, bool) or not isinstance(before, int | float) or not math.isfinite(before)):
        raise ToolError("before must be a time in seconds, as the last page's older gave it.")
    try:
        found = kept_log.recent(request.settings.data_dir, matching=search, before=None if before is None else float(before), limit=limit)
    except kept_log.Unreadable as error:
        monitoring.log("logs folder not readable", error=str(error))
        raise ToolError(UNREADABLE_LOGS) from None
    return {"lines": [log_view(line) for line in found.lines], "older": found.older,
            "note": "Newest first. Pass older as before for the next page." if found.older is not None else "Newest first; no older lines."}


def all_lines(request: Request) -> list[kept_log.Line] | None:
    try:
        found = kept_log.all_lines(request.settings.data_dir)
    except kept_log.Unreadable:
        return None
    return sorted(found, key=lambda line: line.time, reverse=True)


def newest(lines: list[kept_log.Line] | None, wanted: Callable[[kept_log.Line], bool]) -> dict[str, object] | None:
    if lines is None:
        return None
    return next((log_view(line) for line in lines if wanted(line)), None)


def schedule_of(job: dict[str, object]) -> str:
    interval, hour = job.get("interval"), job.get("hour")
    if isinstance(interval, int | float):
        return f"every {int(interval)} s"
    return f"daily at {int(hour) if isinstance(hour, int) else 0:02d}:00 {job.get('zone') or 'UTC'}"


def last_run_of(job: dict[str, object]) -> str:
    started, finished = job.get("started"), job.get("finished")
    if job.get("running"):
        return "running"
    if not isinstance(started, int | float):
        return "not run since Darkroom started"
    if isinstance(finished, int | float) and finished >= started:
        return "finished"
    return "did not finish: it failed or was postponed because the database was busy (see last_log)"


def job_view(job: dict[str, object], lines: list[kept_log.Line] | None) -> dict[str, object]:
    name = str(job.get("name"))
    started, finished = job.get("started"), job.get("finished")
    due = job.get("next_due")
    took = round(finished - started, 1) if isinstance(started, int | float) and isinstance(finished, int | float) and finished >= started else None
    view: dict[str, object] = {"name": name, "schedule": schedule_of(job), "running": bool(job.get("running")), "last_run": last_run_of(job),
                               "last_started": diagnostics.when(started if isinstance(started, int | float) else None),
                               "last_finished": diagnostics.when(finished if isinstance(finished, int | float) else None), "last_seconds": took,
                               "next_due": diagnostics.when(due if isinstance(due, int | float) else None),
                               "woken": bool(job.get("wake_pending")),
                               "last_log": newest(lines, lambda line: line.fields.get("job") == name)}
    if name in RESULT_EVENTS:
        view["last_result"] = newest(lines, lambda line: line.event == RESULT_EVENTS[name])
    return view


def snapshot_of(request: Request) -> list[dict[str, object]] | None:
    return None if request.jobs is None else request.jobs()


def read_jobs(request: Request, args: dict[str, Any]) -> Any:
    found = snapshot_of(request)
    if found is None:
        return {"jobs": [], "note": NO_SCHEDULER}
    lines = all_lines(request)
    out: dict[str, object] = {"now": diagnostics.when(now()), "jobs": [job_view(job, lines) for job in sorted(found, key=lambda job: str(job.get("name")))]}
    if lines is None:
        out["note"] = UNREADABLE_LOGS
    return out


def job_named(request: Request, name: str, lines: list[kept_log.Line] | None) -> dict[str, object] | None:
    found = snapshot_of(request)
    return next((job_view(job, lines) for job in found or () if job.get("name") == name), None)


def read_pixels(request: Request, args: dict[str, Any]) -> Any:
    with db.session(engine_of(request)) as opened:
        listed = diagnostics.pixel_summaries(opened, now(), ZoneInfo(request.settings.timezone))
    lines = all_lines(request)
    return {"pixels": listed, "tend": job_named(request, "pixels.tend", lines), "last_tend": newest(lines, lambda line: line.event == RESULT_EVENTS["pixels.tend"])}


def read_syncthing(request: Request, args: dict[str, Any]) -> Any:
    with db.session(engine_of(request)) as opened:
        return diagnostics.syncthing_state(opened, now())


def backfill_diagnostics_of(lines: list[kept_log.Line] | None, person_id: object) -> dict[str, object]:
    found: dict[str, object] = {}
    for event, name in BACKFILL_DIAGNOSTICS.items():
        line = None if lines is None else next((line for line in lines if line.event == event and line.fields.get("person") == person_id), None)
        found[name] = None if line is None else {"at": diagnostics.when(line.time), **{key: value for key, value in line.fields.items() if key != "person"}}
    return found


def read_immich(request: Request, args: dict[str, Any]) -> Any:
    with db.session(engine_of(request)) as opened:
        people = diagnostics.immich_people(opened)
    lines = all_lines(request)
    for person in people:
        person["backfill_diagnostics"] = backfill_diagnostics_of(lines, person["person_id"])
    return {"immich_configured": bool(request.settings.immich_url), "people": people, "reconcile": job_named(request, "immich.reconcile", lines),
            "minute_check": job_named(request, "immich.check", lines),
            "last_change_seen": newest(lines, lambda line: line.event == RESULT_EVENTS["immich.check"])}


def read_exceptions(request: Request, args: dict[str, Any]) -> Any:
    with db.session(engine_of(request)) as opened:
        return diagnostics.exception_counts(opened, request.settings)


def given(value: object) -> str:
    return "set" if value else "not set"


def sign_in_of(request: Request) -> str:
    settings = request.settings
    if no_auth_allowed(settings):
        return "none (DARKROOM_ALLOW_NO_AUTH)"
    if demo_allowed(settings):
        return "demo"
    return "oidc" if oidc.configured(settings) else "not set up"


def read_settings(request: Request, args: dict[str, Any]) -> Any:
    settings = request.settings
    with db.session(engine_of(request)) as opened:
        page = {name: list(shown.value) if isinstance(shown.value, tuple) else shown.value for name, shown in app_settings.read(opened).items()}
    database = settings.database_url.split(":", 1)[0].split("+", 1)[0] if settings.database_url else "sqlite"
    return {"version": settings.build.shown, "settings_page": page, "configuration": {
        "public_url": settings.public_url or None, "sign_in": sign_in_of(request), "oidc_issuer": settings.oidc_issuer or None,
        "oidc_client_id": given(settings.oidc_client_id), "oidc_client_secret": given(settings.oidc_client_secret),
        "oidc_allowed_groups": list(settings.oidc_allowed_groups), "oidc_allowed_emails": f"{len(settings.oidc_allowed_emails)} listed",
        "immich_url": settings.immich_url or None, "immich_admin_key": given(settings.immich_admin_key),
        "resend_api_key": given(settings.resend_api_key), "alert_email_from": given(settings.alert_email_from), "alert_email_to": given(settings.alert_email_to),
        "allowed_hosts": list(settings.allowed_hosts), "secret_key": settings.key_origin if settings.secret_key else "not set", "database": database,
        "timezone": settings.timezone, "one_container": settings.one_container, "setup_wizard": settings.wizard, "demo": settings.demo,
        "syncthing_key": given(settings.syncthing_key), "browser_token": given(settings.browser_token), "viewer_secret": given(settings.viewer_secret),
        "from_environment": sorted(settings.from_environment)}}


def switched_on(opened: Session) -> bool:
    return app_settings.read(opened)["assistants_act"].value is True


def acting_person(request: Request) -> Person:
    user = request.user
    with db.session(engine_of(request)) as opened:
        if not switched_on(opened):
            raise ToolError(SWITCH_OFF)
        person_id = None if user is None else review.person_of_session(opened, user.sub, user.email)
        person = None if person_id is None else opened.get(Person, person_id)
        if person is None:
            raise ToolError(NO_PERSON)
        opened.expunge(person)
        return person


def run_all_now(request: Request, person: Person) -> dict[str, object]:
    with db.session(engine_of(request), writing=True) as opened:
        ids, _people, _handed = exceptions.ask_all(opened, person.id, now())
    if request.wake is not None:
        request.wake(RUN_NOW_JOB)
    return {"started": "run_all_now", "runs_queued": len(ids), "ids": ids}


def check_exports_now(request: Request, person: Person) -> dict[str, object]:
    try:
        with db.session(engine_of(request)) as opened:
            queued, skipped = exports.check_now(opened, now())
            checks = [{"id": job.id, "account_id": job.account_id, "status": job.status} for job in queued]
    except browser_jobs.Busy as error:
        raise ToolError(f"Nothing was started: {error}") from None
    return {"started": "check_exports_now", "checks_queued": checks, "already_waiting": skipped}


def run_job(request: Request, args: dict[str, Any]) -> Any:
    person = acting_person(request)
    name = args.get("job")
    if not isinstance(name, str) or name not in JOBS:
        raise ToolError(NO_SUCH_JOB.format(jobs=", ".join(JOBS)))
    if name == "run_all_now":
        done = run_all_now(request, person)
    else:
        done = check_exports_now(request, person)
    connection = request.user.grant if request.user is not None and request.user.grant is not None else 0
    monitoring.log("assistant started a job", job=name, connection=connection, person=person.slug)
    return done


TOOLS: list[dict[str, Any]] = [
    {"name": "jobs", "description": "Each scheduled job: its schedule, whether it is running, when it last started and finished and how long it took, whether "
     "the last run finished (a run that failed or was postponed because the database was busy did not), when it is next due, its newest log line and, "
     "for the tend, reconcile, minute check, cleanup, third copies and session recheck, its newest result line.",
     "inputSchema": schema(), "run": read_jobs},
    {"name": "logs", "description": "Darkroom's kept log lines, newest first, as its Logs page shows them: each with its time, process, event and fields. "
     "search filters on the process, event and fields, ignoring case (a job's name, an event such as \"job failed\", a field such as error=). "
     "Pass the reply's older as before for the next page.",
     "inputSchema": schema({"search": {"type": "string", "maxLength": LONGEST_SEARCH, "description": "Only lines containing this text."},
                            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LINES, "description": f"Lines per page (default {DEFAULT_LINES})."},
                            "before": {"type": "number", "description": "Only lines older than this (the previous page's older)."}}),
     "run": read_logs},
    {"name": "pixels", "description": "Each Pixel: the people it serves (ids), whether it is paired, its last sync, its copy queue (queued, placed, held, "
     "and photos that can't be queued by reason), its Syncthing state, and the tend job with its newest result line. " + PLACED_COPIES + PRUNED_AND_TAKEOUT,
     "inputSchema": schema(), "run": read_pixels},
    {"name": "syncthing", "description": "Syncthing as Darkroom knows it: the transport's state (paused when the share check failed, down, running...) and, "
     "per Pixel, whether its device is approved and connected, synced, its completion, the state the phone reports for the folder and the items and bytes it still needs, when it was last seen, its error code and the copies and files "
     "waiting.",
     "inputSchema": schema(), "run": read_syncthing},
    {"name": "immich", "description": "Per person: whether an Immich key is saved, the import state, how far the reconcile has read, the last reconcile "
     "(time and counts) and last failure, and backfill progress (mapped, left, exceptions by reason, last run, and moved: the photos no longer counted as exceptions because they, or the "
     "other half of a Live Photo frozen but not finished, were moved to another person, by the reason still recorded); its newest backfill diagnostics "
     "(photos left pending by cause, by cause and file kind, by cause and size, their bytes, how long they have been pending, how many photos Darkroom says it is on "
     "that the batch no longer selects, by reason and by why, and the person's Immich quota, usage and server version, or the fixed class of why that read failed); "
     + HELD_LIVE_HALVES + HELD_MOTION_CLIPS + "Plus the reconcile job, the minute check and when it last saw a change.",
     "inputSchema": schema(), "run": read_immich},
    {"name": "exceptions", "description": "How many photos are on the Exceptions page, by kind, type, state (needs_you or on_it) and source, "
     "and the open Metadata still differs holds counted by which details differ (capture time, offset, place, description), with the capture-time gap "
     "and the offset shift in buckets, and split by whether the metadata Darkroom sent (google_has_place, google_has_description: Google's, or the file's "
     "own where Google had none) had a place and a description, null when that record can't be read. Immich's side isn't recorded, only inferable: "
     "a place difference where Darkroom sent a place means Immich shows none or another one, and where it sent none, that Immich shows one. "
     "Each of the following counts only photos that need you, in groups with a count: not_settled_none_recorded, the Metadata still differs holds with "
     "no difference recorded, by what was stored (none_stored, unreadable, no_differs, empty_differs) and role (single or live_half, one half of a "
     "Live Photo); backfill_not_settled_items, the backfill photos listed as not settled, by their receipt's state (or no_receipt) and its hold; "
     "unknown_offset_holds, the Missing UTC offset holds, by whether the stored facts (stored, none_stored or unreadable; the facts below are null when "
     "none can be read) have the file's clock (wall_clock) and its own UTC time (file_utc), Google's time (none, zero, before_1900, in_the_future, "
     "usable or unreadable), place_known, media_kind, role, sent_before (tried or sent to Immich already), the newest decision on it (none, open, "
     "undone or superseded) and offset_release (due when the automatic release would take it now, resting when it would but waits after a failed "
     "try, not_due when it never selects it); unusable_holds, the Copy unavailable in Immich holds, by what Immich said of its copy (custody: other_owner, external, offline, unavailable, "
     "not_visible, other_bytes, other, none_recorded or unreadable; or, for a Live Photo's still whose own copy is fine, still_not_linked: Immich links it to "
     "no video, linked_video_unusable: Immich links it to another video that is not the person's own hidden one, or sent_video_missing: the video Darkroom "
     "was to send with it has no Immich copy on record), role, media_kind and the newest decision (decided_by none, person or automatic, "
     "with its action and result); and compound_conflicts, the backfill photos listed as Live Photo conflicts in Immich, by which step wrote them (written_by: "
     "copied_pair, two copies already sent alone sharing one receipt, or pair_preflight, the pair's own check, or no_receipt), whether the pair's "
     "Live Photo is held as a conflict (compound_held_as_conflict), whether any of its receipts was sent before, and the owner's choice (none, "
     "new_live or accept_parts). " + ENRICHMENT_FILL + "moved_photos counts, by kind and type, the photos left off the page and out of every count above "
     "because they were moved to another person, or are one half of a Live Photo the backfill froze but never finished whose other half was moved: Darkroom sends "
     "none of them, and they are listed again if the move no longer stands. Counts only.",
     "inputSchema": schema(), "run": read_exceptions},
    {"name": "settings", "description": "The Settings page's values and Darkroom's configuration. Keys, secrets and email addresses show only whether "
     "they are set.",
     "inputSchema": schema(), "run": read_settings},
    {"name": "run_job", "description": f"Starts one job a person can start, as the member who connected you, once a member has turned on {SWITCH} under "
     "Settings, Assistants (while it is off, every call answers that it is off and where to turn it on). Ask the person before each call. It answers "
     "what the app's own button answers. The jobs: " + "; ".join(f"{name}: {what}" for name, what in JOBS.items()) + ". Cleanup and third copies, "
     "and anything else that deletes or changes a setting, can't be started from here.",
     "inputSchema": schema({"job": {"type": "string", "enum": list(JOBS), "description": "The job to start."}}) | {"required": ["job"]},
     "run": run_job, "acts": True},
]
BY_NAME = {tool["name"]: tool for tool in TOOLS}


def call_tool(name: str, args: dict[str, Any], request: Request) -> str:
    tool = BY_NAME.get(name)
    if tool is None:
        raise ToolError(f"Unknown tool {name}.")
    found = cleaned(tool["run"](request, args), roots_of(request))
    text = json.dumps(found, ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + f"… (cut at {MAX_TEXT:,} characters: narrow it with search or limit)"
    return text


def annotations_of(tool: dict[str, Any]) -> dict[str, bool]:
    if tool.get("acts"):
        return {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
    return {"readOnlyHint": True, "openWorldHint": False}


def listed_tools() -> list[dict[str, Any]]:
    return [{"name": tool["name"], "description": tool["description"], "inputSchema": tool["inputSchema"], "annotations": annotations_of(tool)}
            for tool in TOOLS]


def handle(message: dict[str, Any], request: Request) -> dict[str, Any] | None:
    if "method" not in message or "id" not in message:
        return None
    mid, method, params = message.get("id"), message["method"], message.get("params") or {}

    def ok(result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def fail(code: int, text: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if not isinstance(params, dict):
        return fail(-32602, "params must be an object")
    if method == "initialize":
        asked = params.get("protocolVersion")
        return ok({"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0], "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "darkroom", "version": request.settings.build.version}, "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": listed_tools()})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(args, dict):
            return fail(-32602, "tools/call needs a name and an arguments object")
        try:
            return ok({"content": [{"type": "text", "text": call_tool(name, args, request)}]})
        except ToolError as error:
            return ok({"content": [{"type": "text", "text": str(error)}], "isError": True})
    return fail(-32601, f"Method not found: {method}")
