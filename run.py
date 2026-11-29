from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, inspect
from sqlalchemy.orm import Session

from darkroom import config, monitoring, oidc
from darkroom.providers import exiftool, immich, resend
from darkroom.dates import local_today, utc_now
from darkroom.domain import demo, immich_reconcile, index, legacy, managed_backfill_command, managed_parity_command, managed_switch, managed_switch_command, retention_gate, same_shot_resolution, share_bind, share_check, video_times
from darkroom.domain.managed_switch_command import Result
from darkroom.domain.ingest import run as ingest_run
from darkroom.domain.ingest import unpack
from darkroom.server import auth, handler, jobs, wizard
from darkroom.storage import browser_copy, db, secret_key, secretbox, share, stored_settings
from darkroom.storage.settings_keys import SHARE_SENTINEL
from darkroom.storage.models import Export, ManagedSameShotHold, Person, RecoveryPoint, RetentionAttestation
from darkroom.storage.paths import PIXELS, NotInTheInbox, Photos

DEMO_SESSION_FILE = "demo-session.json"
PIXELS_NOTE = f"{PIXELS}/"


def check_config() -> int:
    loaded = stored_settings.for_check(config.load())
    settings = loaded.settings
    found = [*loaded.problems, *config.problems(settings)]
    try:
        exiftool.version()
    except (exiftool.Missing, OSError) as error:
        found.append(str(error))
    found += oidc.recheck_problems(settings, utc_now().timestamp())
    found += resend.problems(settings)
    missing_key = secret_key.missing_key_problem(settings)
    if missing_key:
        found.append(missing_key)
    for line in found:
        print(f"config: {line}", file=sys.stderr)
    if config.ignored_alert_variables():
        print(f"config: warning: {config.IGNORED_VARIABLES_NOTE}", file=sys.stderr)
    ignored = config.ignored_browser_variables()
    if ignored:
        print(f"config: warning: {config.ignored_browser_note(ignored)}", file=sys.stderr)
    if config.syncthing_switch_set_off():
        print(f"config: warning: {config.SYNCTHING_SWITCH_IGNORED}", file=sys.stderr)
    unbound = share_warning(loaded)
    if unbound:
        print(f"config: warning: {unbound}", file=sys.stderr)
    print(alert_channel(settings))
    print(SYNCTHING_ON)
    print(key_origin_line(settings, missing_key))
    for line in source_lines(loaded):
        print(line)
    if not found:
        print("Configuration looks complete.")
    return 1 if found else 0


SHARE_WARNING = "the working share is not bound ({problem}), so Darkroom places and prunes no Pixel copies; run `python run.py bind-share` once in the container (docs/deploy/share.md)"


def share_warning(loaded: stored_settings.Effective) -> str | None:
    if stored_settings.NOT_READ in loaded.problems or config.demo_allowed(loaded.settings):
        return None
    problem = share_check.sentinel_problem(Photos(loaded.settings.photos_root).root, loaded.recorded.get(SHARE_SENTINEL))
    return None if problem is None else SHARE_WARNING.format(problem=problem)


def alert_channel(settings: config.Settings) -> str:
    if not config.resend_configured(settings):
        return "Alerts: shown on the Status page only (set RESEND_API_KEY, ALERT_EMAIL_FROM and ALERT_EMAIL_TO to email them to the owner)."
    if resend.of(settings) is None:
        return "Alerts: shown on the Status page only, because the Resend settings above need fixing."
    return "Alerts: emailed to the owner through Resend, from the sender address you set."


SYNCTHING_ON = ("Syncthing: on; the one container's init starts it paused with a fresh API key, and Darkroom then shares each Pixel's own _pixels folder, "
                "Send Only, with the Syncthing device ID on its Pixel record, resumes it once the Pixel's copies are checked, and turns local discovery on "
                "(ports 22000 and 21027 on the local network; docs/deploy/one-container.md).")


KEY_ORIGIN_LINES = {
    "environment": "Secret key: from DARKROOM_SECRET_KEY.",
    "file": "Secret key: from the secret-key file in DARKROOM_DATA_DIR.",
    "none": "Secret key: none yet; `python run.py serve` generates one in DARKROOM_DATA_DIR on first start (or set DARKROOM_SECRET_KEY).",
}
NO_KEY_TO_GENERATE = "Secret key: none, and `python run.py serve` will not generate one until the problem above is fixed."


def key_origin_line(settings: config.Settings, missing_key: str | None) -> str:
    return NO_KEY_TO_GENERATE if missing_key else KEY_ORIGIN_LINES[settings.key_origin]


def source_lines(loaded: stored_settings.Effective) -> list[str]:
    return [SOURCES_HEADING, *(f"  {variable}: {source}" for variable, source in loaded.sources.items())]


SOURCES_HEADING = "Where each setting comes from (the environment, then a stored value, then the default; secret values are never shown):"


def seal_secret() -> int:
    settings = config.load()
    if not settings.secret_key:
        print("seal-secret needs DARKROOM_SECRET_KEY or the secret-key file the service generates in DARKROOM_DATA_DIR on first start, the same key the service runs with", file=sys.stderr)
        return 1
    plain = sys.stdin.readline().strip()
    if not plain:
        print("seal-secret reads the value to seal from standard input, for example: printf %s \"$TOPIC\" | python run.py seal-secret", file=sys.stderr)
        return 1
    print(secretbox.seal(plain, settings.secret_key))
    return 0


def copy_browser_state(source: str | None, target: str | None, set_aside: bool) -> int:
    if not source or not target:
        print("copy-browser-state needs --source and --target, for example: python run.py copy-browser-state --source /photos/_browser --target /data/browser", file=sys.stderr)
        return 1
    found = browser_copy.leftovers(Path(target))
    if found:
        print(f"copy-browser-state: {len(found)} unfinished earlier copy folder(s) next to the target, which you may remove by hand: {', '.join(str(each) for each in found)}", file=sys.stderr)
    try:
        copied = browser_copy.copy_browser_state(Path(source), Path(target), utc_now().strftime("%Y%m%dT%H%M%SZ"), config.load().photos_root, set_aside)
    except OSError as error:
        print(f"copy-browser-state: {error}. The source was not changed; an unfinished copy folder next to the target, if any, can be removed by hand.", file=sys.stderr)
        return 1
    print(f"Copied and verified {copied.files} files in {copied.folders} folders into {target}; left out {copied.locks_left_out} browser lock links. The source was not changed.")
    if copied.set_aside is not None:
        print(f"The folder that was at {target} is now {copied.set_aside}.")
    return 0


def migrate(settings: config.Settings | None = None) -> int:
    settings = settings or config.load()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = db.make_engine(db.database_url(settings))
    db.migrate(engine)
    engine.dispose()
    monitoring.log("migrated")
    return 0


def with_stored(settings: config.Settings, engine: Engine) -> config.Settings | None:
    loaded = stored_settings.effective(settings, engine)
    for line in loaded.problems:
        print(f"config: {line}", file=sys.stderr)
    return None if loaded.problems else loaded.settings


def run_job(name: str) -> int:
    from_environment = config.load()
    engine = db.make_engine(db.database_url(from_environment))
    settings = with_stored(from_environment, engine)
    if settings is None:
        engine.dispose()
        return 1
    scheduler = jobs.build(settings, engine)
    if name not in scheduler.jobs:
        print(f"no job called {name}; known jobs: {', '.join(sorted(scheduler.jobs))}", file=sys.stderr)
        return 1
    scheduler.run_one(name, utc_now().timestamp())
    engine.dispose()
    return 0


def run_index(slug: str | None) -> int:
    settings = config.load()
    engine = db.make_engine(db.database_url(settings))
    photos = Photos(settings.photos_root)
    code = 0
    with db.session(engine) as opened:
        people = opened.query(Person).order_by(Person.id)
        if slug:
            people = people.filter(Person.slug == slug)
        found = people.all()
        if slug and not found:
            print(f"no person called {slug}", file=sys.stderr)
            code = 1
        for person in found:
            report = index.index_person(opened, photos, person, utc_now().timestamp())
            monitoring.log("indexed", person=person.slug, new=report.new, unchanged=report.unchanged, changed=report.changed, failed=report.failed)
    engine.dispose()
    return code


def unpack_only_export(opened: Session, settings: config.Settings, person: Person, export: Export, now: float) -> int:
    photos = Photos(settings.photos_root)
    try:
        with ingest_run.account_lock(settings, export.account_id):
            managed_switch.hold(opened, photos, person, "whole_import", export)
            report = unpack.unpack(opened, photos, person, export, now)
    except (ingest_run.Busy, ingest_run.NotReady, managed_switch.Refused) as error:
        print(f"export {export.id}: {error}", file=sys.stderr)
        return 1
    monitoring.log("unpacked", person=person.slug, export=export.id, parts=report.parts_unpacked, skipped=report.parts_skipped, files=report.files, problems=len(report.problems))
    for problem in report.problems:
        print(problem, file=sys.stderr)
    return 1 if report.problems else 0


def import_one(opened: Session, settings: config.Settings, export: Export, now: float) -> int:
    try:
        if export.status == "imported":
            ingest_run.request_import(opened, export.id, Photos(settings.photos_root), now)
            opened.commit()
        done = ingest_run.import_export(opened, settings, export, now)
    except ingest_run.AlreadyImported:
        print(f"Export {export.id} is already imported.")
        return 0
    except (ingest_run.Busy, ingest_run.NotReady, managed_switch.Refused) as error:
        print(f"export {export.id}: {error}", file=sys.stderr)
        return 1
    if done.status in ingest_run.WAITING:
        print(f"export {export.id}: the import did not fail; its last step could not be saved, so it will resume on the server's next import tick or when you run this command again", file=sys.stderr)
        return 1
    if done.status != "done":
        print(f"export {export.id}: {done.error or 'the import failed'}; see the events on the status page", file=sys.stderr)
        return 1
    print(ingest_run.summary_of(export, done))
    return 0


def run_import_takeout(slug: str | None, folder: str | None, unpack_only: bool, account: str | None = None) -> int:
    if not slug:
        print("import-takeout needs --person", file=sys.stderr)
        return 1
    from_environment = config.load()
    engine = db.make_engine(db.database_url(from_environment))
    settings = with_stored(from_environment, engine)
    if settings is None:
        engine.dispose()
        return 1
    photos = Photos(settings.photos_root)
    code = 0
    with db.session(engine) as opened:
        person = opened.query(Person).filter(Person.slug == slug).one_or_none()
        if person is None:
            print(f"no person called {slug}", file=sys.stderr)
            code = 1
        else:
            now = utc_now().timestamp()
            try:
                found = (unpack.register_zips(opened, person, Path(folder), now, account, route=ingest_run.WHOLE, guard_photos=photos) if folder
                         else unpack.inspect_manual_inbox(opened, photos, person, now, account, ingest_run.WHOLE))
            except (unpack.UnpackFailed, managed_switch.Refused, managed_switch.Paused) as error:
                print(str(error), file=sys.stderr)
                found = []
                code = 1
            if not found and not code:
                skipped = unpack.skipped_zips(Path(folder) if folder else photos.manual_inbox(person.slug))
                print(f"{skipped} zip files were skipped because they are links or hard links; copy them in as plain files" if skipped
                      else "no Takeout zip files found to import", file=sys.stderr)
                code = 1
            for export in found:
                code = max(code, unpack_only_export(opened, settings, person, export, now) if unpack_only else import_one(opened, settings, export, now))
    engine.dispose()
    return code


def run_import_legacy(slug: str | None, folder: str | None) -> int:
    if not slug:
        print("import-legacy needs --person", file=sys.stderr)
        return 1
    from_environment = config.load()
    engine = db.make_engine(db.database_url(from_environment))
    settings = with_stored(from_environment, engine)
    if settings is None:
        engine.dispose()
        return 1
    code = 0
    with db.session(engine) as opened:
        person = opened.query(Person).filter(Person.slug == slug).one_or_none()
        if person is None:
            print(f"no person called {slug}", file=sys.stderr)
            code = 1
        else:
            now = utc_now().timestamp()
            try:
                if folder:
                    managed_switch.hold(opened, Photos(settings.photos_root), person, "legacy")
                    opened.commit()
                    legacy.set_source(opened, Photos(settings.photos_root), person, folder, now)
                    opened.commit()
                done = legacy.import_person(opened, settings, person, now, queue=legacy.PixelFolderQueue())
            except (legacy.BadSource, legacy.NoSource, legacy.NotReady, legacy.Busy, managed_switch.Refused, managed_switch.Paused) as error:
                print(f"import-legacy: {error}", file=sys.stderr)
                code = 1
            else:
                print(f"{slug}: {done.new} new files, {done.matched} matched in Google, {done.unmatched} not in Google "
                      f"({done.copied} copied to originals, {done.already_there} already there), {done.already_seen} seen before, {done.ignored} not photos or videos, {done.failed} could not be read")
                code = 1 if done.failed else 0
    engine.dispose()
    return code


def run_person_switch(command: str, slug: str | None, action: str | None, status: Callable[..., Result], on: Callable[..., Result], off: Callable[..., Result]) -> int:
    if not slug or action not in ("on", "off", "status"):
        print(f"{command} needs on, off or status, and --person", file=sys.stderr)
        return 1
    from_environment = config.load()
    engine = db.make_engine(db.database_url(from_environment))
    settings = with_stored(from_environment, engine)
    if settings is None:
        engine.dispose()
        return 1
    code = 0
    with db.session(engine) as opened:
        person = opened.query(Person).filter(Person.slug == slug).one_or_none()
        if person is None:
            print(f"no person called {slug}", file=sys.stderr)
            code = 1
        else:
            now = utc_now().timestamp()
            done = {"status": status, "on": on, "off": off}[action](opened, settings, person, now)
            print("\n".join(done.lines), file=sys.stdout if done.ok else sys.stderr)
            code = 0 if done.ok else 1
    engine.dispose()
    return code


def run_managed_imports(slug: str | None, action: str | None) -> int:
    return run_person_switch("managed-imports", slug, action,
                             lambda opened, settings, person, now: Result(True, tuple(managed_switch_command.status_lines(opened, settings, person, now))),
                             managed_switch_command.turn_on, lambda opened, settings, person, now: managed_switch_command.turn_off(opened, settings, person, now))


def run_managed_backfill(slug: str | None, action: str | None, skip_gps: bool | None = None) -> int:
    if skip_gps is not None and action != "on":
        print("managed-backfill: --skip-missing-gps and --keep-missing-gps go with on", file=sys.stderr)
        return 1
    return run_person_switch("managed-backfill", slug, action,
                             lambda opened, settings, person, now: Result(True, tuple(managed_backfill_command.status_lines(opened, person, now))),
                             lambda opened, settings, person, now: managed_backfill_command.turn_on(opened, settings, person, now, skip_gps=skip_gps),
                             lambda opened, settings, person, now: managed_backfill_command.turn_off(opened, person, now))


def run_managed_parity(slug: str | None, after: str | None) -> int:
    if not slug:
        print("managed-parity needs --person", file=sys.stderr)
        return managed_parity_command.NOT_RUN
    from_environment = config.load()
    engine = db.make_engine(db.database_url(from_environment))
    settings = with_stored(from_environment, engine)
    if settings is None:
        engine.dispose()
        return managed_parity_command.NOT_RUN
    with db.session(engine) as opened:
        person = opened.query(Person).filter(Person.slug == slug).one_or_none()
        if person is None:
            print(f"no person called {slug}", file=sys.stderr)
            engine.dispose()
            return managed_parity_command.NOT_RUN
        done = managed_parity_command.compare(opened, settings, person, after)
        print("\n".join(done.lines), file=sys.stderr if done.refused else sys.stdout)
        opened.rollback()
    engine.dispose()
    return done.code


def run_reconcile_immich(slug: str | None) -> int:
    from_environment = config.load()
    engine = db.make_engine(db.database_url(from_environment))
    settings = with_stored(from_environment, engine)
    if settings is None:
        engine.dispose()
        return 1
    code = 0
    with db.session(engine) as opened:
        people = opened.query(Person).order_by(Person.id)
        found = people.filter(Person.slug == slug).all() if slug else people.all()
        if slug and not found:
            print(f"no person called {slug}", file=sys.stderr)
            code = 1
        for person in found:
            try:
                done = immich_reconcile.reconcile_person(opened, settings, person, utc_now().timestamp(), queue=immich_reconcile.PixelFolderQueue())
            except (immich_reconcile.NotReady, immich_reconcile.Busy, immich.ImmichFailed) as error:
                print(f"reconcile-immich: {person.slug}: {error}", file=sys.stderr)
                code = 1
            else:
                if done.paused:
                    print(f"reconcile-immich: {person.slug}: {managed_switch.RECONCILE_PAUSED}", file=sys.stderr)
                    code = 1
                    continue
                print(f"{person.slug}: {done.listed} listed, {done.stored} stored ({done.copied} copied to originals, {done.already_there} already there), "
                      f"{done.queued} queued for the Pixel folder, {done.ignored} not phone uploads, {done.waiting} waiting, {done.failed} failed"
                      + (f", {done.cataloged} catalogued without a copy" if done.cataloged else ""))
                code = 1 if done.failed else code
    engine.dispose()
    return code


def run_reread_video_times(slug: str | None, apply: bool) -> int:
    from_environment = config.load()
    engine = db.make_engine(db.database_url(from_environment))
    settings = with_stored(from_environment, engine)
    if settings is None:
        engine.dispose()
        return 1
    code = 0
    with db.session(engine) as opened:
        people = opened.query(Person).order_by(Person.id)
        found = people.filter(Person.slug == slug).all() if slug else people.all()
        if slug and not found:
            print("reread-video-times: no such person", file=sys.stderr)
            code = 1
        else:
            try:
                done = video_times.reread(opened, settings, found, utc_now().timestamp(), apply=apply)
            except video_times.Busy as error:
                print(f"reread-video-times: {error}", file=sys.stderr)
                code = 1
            else:
                if not apply:
                    print(video_times.DRY_RUN_HEADING)
                print(done.summary(apply))
                if not apply:
                    print(video_times.DRY_RUN_NOTE)
    engine.dispose()
    return code


def legacy_report() -> int:
    settings = config.load()
    engine = db.make_engine(db.database_url(settings))
    with db.session(engine) as opened:
        for entry in legacy.totals(opened):
            print(legacy.describe(entry))
    engine.dispose()
    return 0


def revoke_sessions(email: str | None, sub: str | None, everyone: bool) -> int:
    if not (email or sub or everyone):
        print("revoke-sessions needs --email, --sub or --all", file=sys.stderr)
        return 1
    settings = config.load()
    engine = db.make_engine(db.database_url(settings))
    with db.session(engine) as opened:
        ended = oidc.revoke_sessions(opened, email=email, sub=sub, everyone=everyone)
    engine.dispose()
    monitoring.log("sessions revoked", count=ended)
    print(f"ended {ended} session{'' if ended == 1 else 's'}")
    return 0


SYNCTHING_PAUSED = "paused"
CONFIRM_BIND = "bind"
NOT_SET_UP = "bind-share: the database has no settings table yet; start the service once (`python run.py serve` migrates it), then run this again"
BIND_BUSY = "bind-share: another bind-share is running in this container; nothing was written. Let it finish, then run this again if it failed"
BIND_PROMPT = f"Type {CONFIRM_BIND} to write a new sentinel on this share and record it: "
BOUND_NOTE = "Bound. Placing and pruning resume at the next hourly tend (or now with `python run.py jobs pixels.tend`); the placed-copy check first writes back every placed copy that is missing. "
OWN_SYNCTHING_PROMPT = (f"Syncthing is Darkroom's own, and Darkroom keeps it paused for every Pixel while this share has no sentinel. "
                        f"No other Syncthing may serve {PIXELS_NOTE} on this server, such as Unraid's Syncthing app or one on the host (docs/deploy/one-container.md, \"Ports already in use\"): "
                        f"an empty replacement would otherwise reach each Pixel as deletions. Type {SYNCTHING_PAUSED} once you have checked that none does: ")
OWN_SYNCTHING_NOT_ALONE = f"bind-share: it was not confirmed that no other Syncthing serves {PIXELS_NOTE}; nothing was written"
OWN_RESUME_NOTE = BOUND_NOTE + ("Darkroom resumes each Pixel's folder in its own Syncthing by itself, once the service's hourly tend has checked that Pixel's copies "
                                "and none is still being written back: there is nothing to resume by hand.")


def asked(prompt: str, expected: str) -> bool:
    print(prompt, end="", flush=True)
    return sys.stdin.readline().strip() == expected


def describe_share(found: share_bind.Found) -> list[str]:
    return [
        f"Share root: {found.root}",
        f"Mounted from: {found.mount.source} ({found.mount.kind}), separate from the container's own filesystem",
        f"Entries at the root: {found.entries}; files under {PIXELS_NOTE}: {found.pixel_files}",
        f"Pixel copies recorded as placed: {found.placed} (any that are missing are written again before the folders are tended)",
        "No sentinel is on this share yet.",
    ]


def bind_locked(settings: config.Settings, engine: Engine, wired: bool, held: share.BindLock) -> int:
    with db.session(engine) as opened:
        try:
            found = share_bind.survey(opened, Photos(settings.photos_root).root, wired, held)
        except share_bind.Refused as refused:
            print(f"bind-share: {refused}", file=sys.stderr)
            return 1
        for line in describe_share(found):
            print(line)
        if not asked(OWN_SYNCTHING_PROMPT, SYNCTHING_PAUSED):
            print(OWN_SYNCTHING_NOT_ALONE, file=sys.stderr)
            return 1
        if not asked(BIND_PROMPT, CONFIRM_BIND):
            print("bind-share: not confirmed; nothing was written", file=sys.stderr)
            return 1
        try:
            share_bind.bind_share(opened, found, utc_now().timestamp(), held)
        except share_bind.Refused as refused:
            print(f"bind-share: {refused}", file=sys.stderr)
            return 1
        except OSError as error:
            print(f"bind-share: the sentinel could not be written ({type(error).__name__}); placing and pruning stay stopped, and the command can be run again", file=sys.stderr)
            return 1
    monitoring.log("share bound")
    print(OWN_RESUME_NOTE)
    return 0


def bind_share() -> int:
    settings = config.load()
    engine = db.make_engine(db.database_url(settings))
    try:
        if not stored_settings.has_table(engine):
            print(NOT_SET_UP, file=sys.stderr)
            return 1
        wired = jobs.tend_checks_placed_copies(jobs.build(settings, engine))
        with contextlib.ExitStack() as stack:
            try:
                held = stack.enter_context(share.bind_lock(settings.data_dir))
            except share.BindBusy:
                print(BIND_BUSY, file=sys.stderr)
                return 1
            except OSError as error:
                print(f"bind-share: the lock in DARKROOM_DATA_DIR could not be taken ({type(error).__name__}); nothing was written", file=sys.stderr)
                return 1
            return bind_locked(settings, engine, wired, held)
    finally:
        engine.dispose()


REOPENED = "the setup wizard is reopened: the next visitor from a private address may claim it, unless someone has already signed in to this Darkroom"
CLOSED_AFTER_TEST = "the setup wizard is closed for good: its test sign-in had passed, so nothing was reopened; finish the rest on Darkroom's own pages"


def reopen_setup() -> int:
    engine = db.make_engine(db.database_url(config.load()))
    with db.session(engine, writing=True) as opened:
        reopened = wizard.reopen(opened)
    engine.dispose()
    monitoring.log("setup wizard reopened" if reopened else "setup wizard closed after its test sign-in; nothing reopened")
    print(REOPENED if reopened else CLOSED_AFTER_TEST)
    return 0


RETENTION_KEPT = "Managed file release is off. Darkroom keeps the inbox copies of managed imports."
RETENTION_ENABLED = "Managed file release is on for Takeout ZIPs and held copies that pass all recovery and file checks."
RETENTION_NOT_MIGRATED = "retention: the database has no retention records table yet; run `python run.py migrate` (or start the service once), then run this again"
BOUNDARY_NOT_STORED = "Nothing was recorded. Run this again with --accept to record that you accept this boundary."
BOUNDARY_TEXT_CURRENT = "text digest: recorded, and it equals the digest of the text shown now"
BOUNDARY_TEXT_CHANGED = "text digest: recorded, and it differs from the digest of the text shown now; the boundary was accepted under other text"
KIND_NAMES: dict[str, str] = {retention_gate.REHEARSAL: "Restore rehearsal", retention_gate.BOUNDARY: "Remote-deletion boundary"}


def retention_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run.py retention")
    actions = parser.add_subparsers(dest="action", required=True)
    rehearsal = actions.add_parser("record-rehearsal")
    for flag in ("--evidence", "--rehearsed-on", "--immich-version", "--darkroom-version", "--database"):
        rehearsal.add_argument(flag, required=True)
    boundary = actions.add_parser("accept-boundary")
    boundary.add_argument("--evidence", required=True)
    boundary.add_argument("--accept", action="store_true")
    actions.add_parser("withdraw").add_argument("which")
    actions.add_parser("status")
    return parser


def when(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%d %H:%M UTC")


def describe_attestation(kind: str, found: retention_gate.Attestation | None) -> list[str]:
    if found is None:
        return [f"{KIND_NAMES[kind]}: not recorded"]
    lines = [f"{KIND_NAMES[kind]}: recorded {when(found.recorded_at)} (record {found.id})", f"  evidence: {found.evidence_url}"]
    if found.rehearsed_on is not None:
        lines.append(f"  rehearsed on {found.rehearsed_on}: Immich {found.immich_version}, Darkroom {found.darkroom_version}, {found.database_kind} database")
    if found.kind == retention_gate.BOUNDARY:
        lines.append(f"  {BOUNDARY_TEXT_CURRENT if retention_gate.accepts_current_text(found) else BOUNDARY_TEXT_CHANGED}")
        lines.append(f"  text sha-256: {found.boundary_text_sha256}")
    return lines


def retention_action(opened: Session, args: argparse.Namespace, today: str, *, release_enabled: bool = False) -> list[str]:
    now = utc_now().timestamp()
    release_status = RETENTION_ENABLED if release_enabled else RETENTION_KEPT
    if args.action == "record-rehearsal":
        rehearsal = retention_gate.checked_rehearsal(args.evidence, args.rehearsed_on, args.immich_version, args.darkroom_version, args.database, today)
        return ["Recorded:", *describe_attestation(retention_gate.REHEARSAL, retention_gate.record_rehearsal(opened, now, rehearsal)), release_status]
    if args.action == "accept-boundary":
        retention_gate.checked_evidence(args.evidence)
        if not args.accept:
            return [retention_gate.BOUNDARY_TEXT, BOUNDARY_NOT_STORED]
        return [retention_gate.BOUNDARY_TEXT, "Recorded:", *describe_attestation(retention_gate.BOUNDARY, retention_gate.accept_boundary(opened, now, args.evidence)),
                release_status]
    if args.action == "withdraw":
        found = retention_gate.withdraw(opened, now, args.which)
        return [f"Withdrawn: {KIND_NAMES[found.kind]} (record {found.id}). It no longer counts."]
    current = retention_gate.status(opened)
    return [*describe_attestation(retention_gate.REHEARSAL, current.rehearsal), *describe_attestation(retention_gate.BOUNDARY, current.boundary),
            f"Withdrawn records: {current.withdrawn}", *retention_gate.recovery_status(opened, now, release_enabled=release_enabled), release_status]


RECOVERY_NOT_MIGRATED = "recovery-point: the database has no recovery points table yet; run `python run.py migrate` (or start the service once), then run this again"
RECOVERY_UNREACHABLE = ("recovery-point begin: Immich answered for no photo, so recovery point {id} was recorded as failed with an empty manifest; "
                        "do not treat the backup that follows as covering anything, and run this again once Immich answers")


def recovery_point_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run.py recovery-point")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("begin")
    finishing = actions.add_parser("finish")
    finishing.add_argument("point")
    finishing.add_argument("--status", required=True)
    for flag in ("--taken-at", "--kept-for-days", "--scopes", "--tool", "--snapshot"):
        finishing.add_argument(flag)
    return parser


def finish_recovery_point(engine: Engine, args: argparse.Namespace) -> int:
    try:
        point_id = retention_gate.point_number(args.point)
        report = retention_gate.checked_report(args.status, args.taken_at, args.kept_for_days, args.scopes, args.tool, args.snapshot)
        with db.session(engine) as opened:
            finished = retention_gate.finish(opened, utc_now().timestamp(), point_id, report)
    except retention_gate.Refused as refused:
        monitoring.log("recovery point finish refused", reason=refused.reason)
        print(f"recovery-point finish: {refused}; nothing was recorded", file=sys.stderr)
        return 1
    if finished.failure == retention_gate.SCOPES_MISSING:
        print(f"recovery point {finished.point_id} was recorded as failed: the report did not name all of {', '.join(retention_gate.SCOPES)}, "
              "so it covers nothing; fix the backup job and run it again", file=sys.stderr)
        return 1
    if finished.state == "failed":
        print(f"recovery point {finished.point_id} recorded as failed, as the backup job reported; it covers nothing and cleanup stays paused until a later backup succeeds")
        return 0
    print(f"recovery point {finished.point_id} recorded as succeeded; it counts until {when(finished.kept_until or 0.0)}")
    return 0


def recovery_point(argv: list[str]) -> int:
    args = recovery_point_parser().parse_args(argv)
    settings = config.load()
    engine = db.make_engine(db.database_url(settings))
    try:
        if not inspect(engine).has_table(RecoveryPoint.__tablename__):
            print(RECOVERY_NOT_MIGRATED, file=sys.stderr)
            return 1
        if args.action == "finish":
            return finish_recovery_point(engine, args)
        begun = retention_gate.begin(engine, settings, utc_now().timestamp())
    finally:
        engine.dispose()
    if begun.state == "failed":
        print(RECOVERY_UNREACHABLE.format(id=begun.point_id), file=sys.stderr)
        return 1
    print(f"recovery point {begun.point_id} opened: {begun.listed} photos listed, {begun.confirmed} confirmed in Immich and in its manifest, {begun.refused} left out")
    return 0


def retention(argv: list[str]) -> int:
    args = retention_parser().parse_args(argv)
    settings = config.load()
    engine = db.make_engine(db.database_url(settings))
    if not inspect(engine).has_table(RetentionAttestation.__tablename__):
        engine.dispose()
        print(RETENTION_NOT_MIGRATED, file=sys.stderr)
        return 1
    if args.action == "status" and not inspect(engine).has_table(RecoveryPoint.__tablename__):
        engine.dispose()
        print(RECOVERY_NOT_MIGRATED, file=sys.stderr)
        return 1
    try:
        with db.session(engine) as opened:
            lines = retention_action(opened, args, local_today(settings.timezone), release_enabled=settings.managed_release)
    except retention_gate.Refused as refused:
        monitoring.log("retention command refused", reason=refused.reason)
        print(f"retention {args.action}: {refused}; nothing was recorded", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print("\n".join(lines))
    return 0


SAME_SHOT_NOT_MIGRATED = "same-shot: the database has no same-shot holds table yet; run `python run.py migrate` (or start the service once), then run this again"


def same_shot_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run.py same-shot")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list").add_argument("--person", required=True)
    resolving = actions.add_parser("resolve")
    resolving.add_argument("--person", required=True)
    resolving.add_argument("--hold", type=int)
    resolving.add_argument("--action", required=True, choices=same_shot_resolution.ACTIONS)
    resolving.add_argument("--asset")
    resolving.add_argument("--tier2", action="store_true")
    return parser


def same_shot_bulk(opened: Session, settings: config.Settings, person: Person, args: argparse.Namespace) -> int:
    if args.tier2 == (args.hold is not None):
        print(f"same-shot: {same_shot_resolution.HOLD_OR_TIER2}; nothing changed", file=sys.stderr)
        return 1
    if args.action != same_shot_resolution.TIER2_ACTION:
        print(f"same-shot: {same_shot_resolution.TIER2_NEEDS_ACTION}; nothing changed", file=sys.stderr)
        return 1
    if args.asset is not None:
        print(f"same-shot: {same_shot_resolution.TIER2_NO_HOLD}; nothing changed", file=sys.stderr)
        return 1
    done = same_shot_resolution.tier2(opened, settings, None, person, None, utc_now().timestamp())
    print(f"same-shot tier 2: {done.resolved} marked already in Immich, {done.left} left for you, {done.unavailable} not done because Immich could not be asked")
    return 1 if done.unavailable else 0


def same_shot(argv: list[str]) -> int:
    args = same_shot_parser().parse_args(argv)
    from_environment = config.load()
    engine = db.make_engine(db.database_url(from_environment))
    try:
        if not inspect(engine).has_table(ManagedSameShotHold.__tablename__):
            print(SAME_SHOT_NOT_MIGRATED, file=sys.stderr)
            return 1
        settings = with_stored(from_environment, engine)
        if settings is None:
            return 1
        with db.session(engine) as opened:
            person = opened.query(Person).filter(Person.slug == args.person).one_or_none()
            if person is None:
                print(f"no person called {args.person}", file=sys.stderr)
                return 1
            if args.action == "list":
                print("\n".join(same_shot_resolution.lines(same_shot_resolution.listing(opened, person), settings.immich_url)))
                return 0
            if args.tier2 or args.hold is None:
                return same_shot_bulk(opened, settings, person, args)
            try:
                done = same_shot_resolution.act(opened, settings, None, person, args.hold, args.action, args.asset, None, utc_now().timestamp())
            except same_shot_resolution.NoSuchHold:
                print(f"same-shot: person {person.slug} has no hold {args.hold}; nothing changed", file=sys.stderr)
                return 1
            except (same_shot_resolution.Refused, same_shot_resolution.Conflict, same_shot_resolution.Unavailable) as refused:
                monitoring.log("same-shot command refused", action=args.action)
                print(f"same-shot {args.action}: {refused}; nothing changed", file=sys.stderr)
                return 1
            print(f"hold {done.id}: {done.status}")
            return 0
    finally:
        engine.dispose()


def demo_settings(folder: str) -> config.Settings:
    root = Path(folder)
    return dataclasses.replace(config.load(), data_dir=root / "data", photos_root=root / "photos", database_url="", demo=True)


def occupied(folder: Path) -> bool:
    return folder.exists() and (not folder.is_dir() or any(folder.iterdir()))


def write_demo_session(settings: config.Settings, token: str) -> Path:
    target = settings.data_dir / DEMO_SESSION_FILE
    body = json.dumps({"cookie": auth.SESSION_COOKIE, "token": token, "sub": demo.MEMBER.sub, "name": demo.MEMBER.name}).encode()
    handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "wb") as out:
        out.write(body)
    return target


def seed_demo(settings: config.Settings) -> tuple[demo.Summary, Path]:
    migrate(settings)
    engine = db.make_engine(db.database_url(settings))
    try:
        with db.session(engine) as opened:
            now = utc_now()
            summary = demo.seed(opened, Photos(settings.photos_root), settings, now.date())
            token = demo.sign_in(opened, settings, now.timestamp())
            return summary, write_demo_session(settings, token)
    finally:
        engine.dispose()


def unseed(settings: config.Settings) -> None:
    for root in (settings.photos_root, settings.data_dir):
        entries = sorted(root.rglob("*"), key=lambda path: len(path.parts), reverse=True) if root.is_dir() else []
        for path in entries:
            if path.is_dir():
                with contextlib.suppress(OSError):
                    path.rmdir()
            else:
                path.unlink(missing_ok=True)


def run_demo(folder: str | None) -> int:
    if not folder:
        print("demo needs --data DIR, an empty folder for its made-up data; it never uses the configured data folder or photo root", file=sys.stderr)
        return 1
    settings = demo_settings(folder)
    refused = config.demo_misused(settings)
    if refused:
        print(f"demo: {refused}", file=sys.stderr)
        return 1
    for where in (settings.data_dir, settings.photos_root):
        if occupied(where):
            print(f"demo: {where} already holds something; point --data at an empty folder", file=sys.stderr)
            return 1
    settings.photos_root.mkdir(parents=True, exist_ok=True)
    try:
        summary, session_file = seed_demo(settings)
    except (exiftool.Missing, OSError) as error:
        unseed(settings)
        print(f"demo: {error}; nothing was left under {folder}, so the same folder can be used again", file=sys.stderr)
        return 1
    print(f"Seeded {summary.people} made-up people with {summary.accounts} Google accounts, {summary.pixels} Pixels, "
          f"{summary.originals} originals ({summary.indexed} indexed, {summary.failed} failed) and {summary.alerts} open alert{'' if summary.alerts == 1 else 's'}.")
    print(f"Serve it with: DARKROOM_DEMO=1 DARKROOM_DATA_DIR={settings.data_dir} DARKROOM_PHOTOS_ROOT={settings.photos_root} python run.py serve")
    print(f"The demo member's session cookie is in {session_file} (the browser driver of a later issue sets it for you); "
          f"or add DARKROOM_ALLOW_NO_AUTH=1 instead of DARKROOM_DEMO=1 to browse as the local owner.")
    return 1 if summary.failed else 0


def serve_worker_api(settings: config.Settings, engine: Engine) -> handler.WorkerSocketServer | None:
    if not settings.one_container:
        return None
    try:
        server = handler.make_worker_server(settings, engine=engine)
    except (handler.SocketRefused, OSError) as error:
        monitoring.log("the browser worker's API is not served", reason=str(error) if isinstance(error, handler.SocketRefused) else type(error).__name__, level="warning")
        return None
    threading.Thread(target=server.serve_forever, name="worker-api", daemon=True).start()
    monitoring.log("serving the browser worker's API on its private socket")
    return server


def log_started(settings: config.Settings) -> None:
    monitoring.log("darkroom started", version=settings.build.version, commit=settings.build.commit)


def serve() -> int:
    settings = config.load()
    refused = config.refuses_to_start(settings)
    if refused:
        for line in refused:
            print(f"config: {line}", file=sys.stderr)
        return 1
    ignored = config.ignored_browser_variables()
    if ignored:
        monitoring.log(config.ignored_browser_note(ignored), level="warning")
    if config.syncthing_switch_set_off():
        monitoring.log(config.SYNCTHING_SWITCH_IGNORED, level="warning")
    migrate(settings)
    try:
        Photos(settings.photos_root).share_inbox()
    except (OSError, NotInTheInbox) as error:
        monitoring.log("inbox folders not shared with the browser worker", error=type(error).__name__)
    engine = db.make_engine(db.database_url(settings))
    try:
        settings = secret_key.ensure(settings, engine)
    except secret_key.Refused as refused:
        engine.dispose()
        print(f"config: {refused}", file=sys.stderr)
        return 1
    loaded = stored_settings.effective(settings, engine)
    settings = loaded.settings
    unusable = [*loaded.problems, *config.refuses_to_start(settings)]
    if unusable:
        engine.dispose()
        for line in unusable:
            print(f"config: {line}", file=sys.stderr)
        return 1
    scheduler = jobs.for_serving(settings, engine, utc_now().timestamp())
    scheduler.start(lambda: utc_now().timestamp())
    server = handler.make_server(settings, engine=engine)
    worker_api = serve_worker_api(settings, engine)
    log_started(settings)
    monitoring.log("serving", port=server.server_address[1])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        scheduler.stop()
        server.server_close()
        if worker_api is not None:
            worker_api.shutdown()
            worker_api.server_close()
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="run.py")
    parser.add_argument("command", choices=["serve", "check-config", "migrate", "jobs", "index", "import-takeout", "import-legacy", "reconcile-immich", "reread-video-times", "legacy-report", "revoke-sessions", "demo", "seal-secret", "bind-share", "reopen-setup", "retention", "recovery-point", "same-shot",
                                            "copy-browser-state", "managed-imports", "managed-backfill", "managed-parity"])
    parser.add_argument("name", nargs="?")
    parser.add_argument("--person")
    parser.add_argument("--dir")
    parser.add_argument("--data")
    parser.add_argument("--account")
    parser.add_argument("--unpack-only", action="store_true")
    parser.add_argument("--email")
    parser.add_argument("--sub")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--source")
    parser.add_argument("--target")
    parser.add_argument("--set-aside", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--skip-missing-gps", action="store_true")
    parser.add_argument("--keep-missing-gps", action="store_true")
    parser.add_argument("--after")
    if argv[:1] == ["retention"]:
        return retention(argv[1:])
    if argv[:1] == ["same-shot"]:
        return same_shot(argv[1:])
    if argv[:1] == ["recovery-point"]:
        return recovery_point(argv[1:])
    args = parser.parse_args(argv)
    if args.command == "demo":
        return run_demo(args.data)
    if args.command == "seal-secret":
        return seal_secret()
    if args.command == "bind-share":
        return bind_share()
    if args.command == "reopen-setup":
        return reopen_setup()
    if args.command == "copy-browser-state":
        return copy_browser_state(args.source, args.target, args.set_aside)
    if args.command == "revoke-sessions":
        return revoke_sessions(args.email, args.sub, args.all)
    if args.command == "index":
        return run_index(args.person)
    if args.command == "import-takeout":
        return run_import_takeout(args.person, args.dir, args.unpack_only, args.account)
    if args.command == "import-legacy":
        return run_import_legacy(args.person, args.dir)
    if args.command == "managed-imports":
        return run_managed_imports(args.person, args.name)
    if args.command == "managed-backfill":
        if args.skip_missing_gps and args.keep_missing_gps:
            print("managed-backfill: use --skip-missing-gps or --keep-missing-gps, not both", file=sys.stderr)
            return 1
        return run_managed_backfill(args.person, args.name, True if args.skip_missing_gps else False if args.keep_missing_gps else None)
    if args.command == "managed-parity":
        return run_managed_parity(args.person, args.after)
    if args.command == "reconcile-immich":
        return run_reconcile_immich(args.person)
    if args.command == "reread-video-times":
        return run_reread_video_times(args.person, args.apply)
    if args.command == "legacy-report":
        return legacy_report()
    if args.command == "jobs":
        if not args.name:
            parser.error("jobs needs the name of a job")
        return run_job(args.name)
    if args.command == "migrate":
        return migrate()
    return serve() if args.command == "serve" else check_config()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
